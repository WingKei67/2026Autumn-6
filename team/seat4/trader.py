"""
6 Rings — trader bot.

The week-2 ShockSwitchTrader plus SHOCK handling, a reaction guarantee,
a reject-free order flow, an IPO indication, its own books and a
reconnect loop that survives a full session.

Notes:
- The parent ShockSwitchTrader (team/seat4/alpha_base.py) does nothing in
  quiet markets and trades only on a CALENDAR_EVENT (earnings, macro prints):
    pct > 0 → RIDE: buy at once, sell into the overshoot
    pct < 0 → FADE: sell what we hold, buy back past the trough, sell the bounce
- This file adds six things on top of the parent:
    ① SHOCK: a teacher-injected shock carries target prices but no pct →
       derive pct ourselves and hand it to the parent's same logic
    ② Reaction guarantee: at least one order within REACT_AFTER_TICKS venue ticks of
       every event (course rule)
    ③ No rejects:
         - IOC orders only: any unfilled part is cancelled at once and never
           piles up on the book
         - at most one order in flight per symbol (sent, fill not yet back)
         - update local position and cash on the fill itself, without waiting
           for the PortfolioUpdate that arrives a few ticks later
         - per-seat position cap SEAT_POSITION_CAP (the team's 800-share
           limit is split across the seats)
         - no orders during the auctions or after the close
    ④ IPO indication: bid the top of the range, for as many shares as this
       seat can still hold under its cap, and no more than cash allows
    ⑤ Books (team/ledger.py): position, average entry, realized/unrealized
       P&L and fees per symbol, built from fills only, resynced from the
       exchange on every (re)connect and reconciled against it at the close
    ⑥ Survival: reconnect with exponential backoff + jitter, rebuild state
       from the first snapshot after a reconnect, log every handshake, ack,
       reject and fill to logs/<seat>_<time>.log

Run one seat (the seats' SEAT_POSITION_CAP must sum to at most the team limit):
    TEAM_ID=6_rings_trader_2 TICK_INTERVAL=0.1 SEAT_POSITION_CAP=150 python -m team.trader_4

Record reconnect evidence (drop the socket once, 300 s after start):
    DROP_AFTER_S=300 TEAM_ID=6_rings_trader_2 python -m team.trader_4

Backtest on a recorded class session:
    python week2/week02_event_backtest.py sessions/<tape>.jsonl \\
        --module team/trader.py --bot MyTrader --tick 0.1
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import os
import pathlib
import random
import time

import websockets

from arena import Signal                    # must come first: it puts engine/ on sys.path for the imports below
from arena.trader import _AdaptedTraderBot  # the SDK plumbing: connect, receive, call on_tick every tick
import trader.config as _config             # _config.TEAM_ID = the name of this seat
from trader.trader import MarketData, _print_startup
from pydantic import TypeAdapter, ValidationError
from shared.messages import (AnyExchangeMessage, BookSnapshot, ErrorMsg, Leaderboard, OrderAck,
                             PlaceOrder, PortfolioUpdate, SessionEvent, TradeExecution)
from team.seat4.ledger import Ledger
from team.seat4.risk import Decision, RiskLimits, RiskManager
from team.seat4.desk_tells import DESK_ID, Tell, TellDetector
from team.seat4.alpha_base import ShockSwitchTrader
from team.seat4.alpha_base import _net_worth as _nw
from dataclasses import dataclass


@dataclass
class Ride:
    """⑧ One event trade: enter with the announced move, exit back to pos0."""

    symbol: str
    dir: int                 # +1 long, −1 short
    pre: float               # last two-sided mid when the news broke
    pct: float               # announced signed move
    t0: float                # bot clock when we heard it
    pos0: int                # position before the event — the exit returns here
    risk_frac: float         # × net worth for this symbol
    target: int | None = None
    state: str = "enter"     # enter → hold → exit → done
    best: float = float("-inf")
    halted_seen: bool = False
    resumed_at: float | None = None
    done_at: float | None = None
    kind: str = "event"      # "event" (CALENDAR_EVENT/SHOCK) | "flash" (week-7 FLASH fade)
    hold_s: float = 0.0      # flash: how long the jump takes to walk back
    fade: bool = True        # flash: False = fees eat the edge → one compliance order only

# ① A SHOCK carries no ramp shape (ramp_ticks / overshoot): reuse the last CALENDAR_EVENT's
DEFAULT_RAMP_TICKS = 15       # before any CALENDAR_EVENT has been seen (exchange default)
DEFAULT_OVERSHOOT = 1.3
MAX_SHOCK_PCT = 0.20          # a derived move above 20% means our price is stale → don't trade

# ② Reaction guarantee
REACT_AFTER_TICKS = 20        # fallback after 20 venue ticks; grading window is 60
REACT_BID_DISCOUNT = 0.02     # that order: a 1-share IOC bid 2% under the best bid (won't fill, just "reacts")

# ③ No rejects
# In flight = sent and not yet answered. The venue answers every order with exactly
# one OrderAck or one ErrorMsg, and an IOC's fills follow its ACK in the same handler,
# so an order is over ACK_GRACE_S after its ACK. INFLIGHT_TTL_S is only the fallback
# for an answer that never comes (Nov 6 live: ACKs took 2–6 s at event time).
INFLIGHT_TTL_S = float(os.environ.get("INFLIGHT_TTL_S", "8.0"))
ACK_GRACE_S = 0.3
EXIT_CAP = 0.01                # an exit never pays more than 1% through the venue mark (stale far quotes)
ORDER_RATE_MAX = int(os.environ.get("ORDER_RATE_MAX", "12"))   # orders per rolling second (venue: 20/tick)
RATE_LIMIT_COOLDOWN_S = 1.5    # a RATE_LIMITED reject → send nothing for this long
SEAT_POSITION_CAP = int(os.environ.get("SEAT_POSITION_CAP", "150"))   # max shares this seat holds per symbol
AUCTION_EVENTS = ("SESSION_PREOPEN", "SESSION_PRECLOSE")   # auctions accept limit orders only; we stay out

# ⑪ Phase 3 risk layer (team/risk.py): pre-trade limits, stops, kill switch, halt guard
ENTRY_WAIT_S = 10.0            # ⑫ longest a symbol waits for the leaderboard's entry price before it trades
STOP_EXIT_CAP = 0.03           # a stop / flatten pays up to 3% through the mark to get out (LULD band 8%)
RISK_LOG_EVERY_S = 10.0        # one "RISK BLOCK" line per (symbol, reason) per 10 s — no log storm

# ⑫ Finale (week 10): the NEWS tape and the house desk's tells. Both are graded on the
#    DIRECTION of our net orders in a short window, not on P&L, so the orders are small.
NEWS_ON = os.environ.get("NEWS_ON", "1") != "0"
NEWS_LOCK_S = 60.0             # after a directional headline, nothing on that stock may trade against it
NEWS_NOTIONAL = float(os.environ.get("NEWS_NOTIONAL", "1000"))   # $ per headline when fees are low
TELLS_ON = os.environ.get("TELLS_ON", "1") != "0"
TELL_SYMBOLS = os.environ.get("TELL_SYMBOLS", "auto:4")          # "auto:N" = the N cheapest names, or "AAPL,AMD"
TELL_MIN_GAP_S = float(os.environ.get("TELL_MIN_GAP_S", "15"))   # per symbol
TELL_MAX_PER_HOUR = int(os.environ.get("TELL_MAX_PER_HOUR", "120"))
TELL_LOCK_S = 6.0              # the graded window after a tell is a few ticks
NEWS_ORDER_TTL_S = 20.0        # a headline's order waits this long for its symbol to be free (in flight, grace)
TELL_ORDER_TTL_S = 2.0         # a tell's order: the desk's burst starts three ticks after the tell
SIGNAL_DEAR_FEE = 0.005        # taker above 50 bps: every finale signal order is 1 share
SIGNAL_SLIP = 0.003            # IOC 0.3% through the touch
SIGNAL_EMPTY_BOOK_SLIP = 0.01  # no touch on that side: 1% through the mark (LULD band 8%)

# ④ IPO
IPO_CASH_BUFFER = 0.95        # subscribe with at most 95% of cash: an indication above cash is a reject

# ⑦ Week 5: circuit breakers, stops and forced liquidation are live
VENUE_POSITION_LIMIT = int(os.environ.get("VENUE_POSITION_LIMIT", "800"))  # season/week05.json position_limit
HALT_EVENTS = ("TRADING_HALT", "MARKET_HALT")        # TRADING_HALT names one symbol; MARKET_HALT is market-wide
RESUME_EVENTS = ("TRADING_RESUMED", "MARKET_RESUMED")
REJECT_BUDGET = 5              # course rule is "fewer than 10 rejected orders": stop well short
DERISK_ON_MARGIN_CALL = True   # MARGIN_CALL → stop opening plans; the venue liquidates at MAINTENANCE_MARGIN

# ⑧ Week 6: the two-sided event rider (shorts are allowed this week).
#    A CALENDAR_EVENT carries the signed move the instant it fires: go WITH it at once
#    (long if pct > 0, SHORT if pct < 0) on every affected symbol, then get out on a
#    take-profit / trailing stop / time stop — or right after a halt resumes.
#    W6_RIDE=0 falls back to the week-5 long-only ShockSwitchTrader logic.
W6_RIDE = os.environ.get("W6_RIDE", "1") != "0"
SHORTS_ALLOWED = os.environ.get("SHORTS_ALLOWED", "1") != "0"
RIDE_ENTRY_FRAC = 0.5          # pay at most half the announced move to get in
RIDE_ENTRY_WINDOW_S = 4.0      # entry only in the first ~4 venue ticks: later the book has moved
RIDE_TP_FRAC = 1.0             # take profit once the exit side reaches the full announced move
RIDE_TRAIL_FRAC = 0.35         # …or once it gives back 35% of |pct| from the best seen
RIDE_ARM_TRAIL_S = 8.0         # trailing stop armed after ~half the 15-tick ramp
RIDE_STOP_FRAC = 0.5           # hard stop: exit side moved half |pct| AGAINST us
RIDE_TIME_STOP_S = 45.0        # ramp 15 + settle 7: by ~45 s the edge is gone
RIDE_MIN_HOLD_S = 3.0          # no exit decision in the first 3 s (live: TP fired on a phantom bid)
RIDE_RESUME_WAIT_S = 3.0       # after a halt resumes, let the book reprice before exiting
RIDE_MAX_CHUNK = 150           # shares per IOC
RIDE_RISK_SINGLE = float(os.environ.get("RIDE_RISK_SINGLE", "0.30"))   # × net worth, single-name event
RIDE_RISK_MARKET = float(os.environ.get("RIDE_RISK_MARKET", "0.60"))   # × net worth, split over all names
RIDE_MIN_PCT = 0.01            # floor; the live filter below also scales with the published taker fee
RIDE_CAPTURE = 0.6             # Nov 6 live: we kept ~half the move at best → assume 60%
RIDE_FEE_MULT = 2.5            # trade only if RIDE_CAPTURE × |pct| > 2.5 × taker (round trip + margin)
PHANTOM_TOL = 0.005            # an exit-side quote >0.5% better than the venue mark is stale/phantom
SSR_TRIGGER_PCT = float(os.environ.get("SSR_TRIGGER_PCT", "0.06"))   # season/week06.json config
SSR_MARGIN = 0.005             # treat a symbol as SSR 0.5% before the venue's trigger
RIDE_EXIT_SLIP = 0.005         # exits walk 0.5% through the touch (IOC, never rests)
RIDE_MAX_ORDERS = 15           # orders per loop pass (venue quota: 20/tick, burst 60)
RIDE_LATE_FILL_S = 90.0
# ⑩ Week 7 FLASH: an unannounced 1.5–2.5% jump on one venue that walks back within
#    revert_ticks (~2 s). Course rule: an order on that symbol within 5 s for ≥ 1/4 of
#    flashes. We FADE it (sell a jump up, buy a jump down, back to pos0 after the revert)
#    when the edge beats the fees; otherwise one 1-share IOC far from the touch (never
#    fills, no fee, no cancel fee) so every flash is still answered.
FLASH_ON = os.environ.get("FLASH_ON", "1") != "0"
FLASH_QTY = int(os.environ.get("FLASH_QTY", "100"))
FLASH_ENTRY_FRAC = 0.5         # fade only while at least half the jump is still in the book
FLASH_CAPTURE = 0.75           # expected share of |pct| we keep
FLASH_EDGE_MIN = 0.002         # …must beat 2 × taker + 20 bps
FLASH_PRE_LOOKBACK_S = 1.0     # "pre-flash" mid = the mid ~1 s before the FLASH event
FLASH_MAX_HOLD_S = 8.0
FLASH_PING_DISCOUNT = 0.03     # compliance order: 1 share 3% through the market (LULD band is 8%)
# Client-side token bucket in front of the venue quota (week 7: 8 orders+cancels/tick,
# burst ×3). Quota rejects must stay under 5% of our messages.
ORDER_BUCKET_RATE = float(os.environ.get("ORDER_BUCKET_RATE", "6"))    # tokens per second
ORDER_BUCKET_CAP = float(os.environ.get("ORDER_BUCKET_CAP", "14"))     # burst        # a fill landing after a ride ended re-opens it to flatten the orphan
# IPO: bid LOW. Week 6 only grades that we bid; a bid at the bottom of the range is
# filled only if the book is undersubscribed, and avoids the winner's curse when it is hot.
IPO_BID_QTY = int(os.environ.get("IPO_BID_QTY", "50"))
IPO_BID_AT = os.environ.get("IPO_BID_AT", "lo")     # "lo" | "hi" | a dollar price

# ⑤⑥ Books and survival
BACKOFF_MIN_S, BACKOFF_MAX_S = 1.0, 30.0   # reconnect waits 1 s, 2 s, 4 s … up to 30 s, times a random jitter
STABLE_S = 30.0                             # a connection that lived 30 s was healthy: restart the backoff at 1 s
STATUS_EVERY_S = 30.0                       # log the books every 30 s
ACCRUAL_MAX_ABS, ACCRUAL_MAX_FRAC = 5.0, 1e-4   # largest cash gap per leaderboard row taken as interest/carry
DROP_AFTER_S = float(os.environ.get("DROP_AFTER_S", "0"))   # > 0: close the socket once after N s (reconnect evidence)
STATE_DIR = pathlib.Path(__file__).resolve().parent.parent / "state"   # team/state/, gitignored
LOG_DIR = pathlib.Path(__file__).resolve().parents[2] / "logs"

# The wire: every exchange → bot frame is one model of this discriminated union on `type`
WIRE: TypeAdapter[AnyExchangeMessage] = TypeAdapter(AnyExchangeMessage)


class MyTrader(ShockSwitchTrader):
    """ShockSwitchTrader + SHOCK handling + reaction guarantee + reject-free orders + IPO.
    The strategy itself is the parent's event strategy plus the additions above."""

    def __init__(self) -> None:
        super().__init__()
        self._venue_tick = 0
        self.ramp_ticks = DEFAULT_RAMP_TICKS
        self.overshoot = DEFAULT_OVERSHOOT
        self._unanswered: list[tuple[int, set[str]]] = []   # events not yet answered: (venue_tick, symbols)
        self._inflight: dict[str, list] = {}                  # orders in flight: symbol → [side, unfilled qty, sent at]
        self._refs: dict[str, float] = {}                     # symbol → the exchange's fair price ref_price (for SHOCK)
        self._portfolio = None                                # set by _Bot: on_ipo gets no portfolio argument
        self._halted: set[str] = set()                        # ⑦ symbols the venue has halted (orders would be rejected)
        self._market_halt = False                             # ⑦ market-wide halt: every symbol is closed
        self._margin_called = False                           # ⑦ MARGIN_CALL seen → stop opening new plans
        self._blocked: set[str] = set()                       # ⑦ symbols whose last order was rejected
        self._rejects = 0                                     # ⑦ our own count, for the reject budget
        self.rides: dict[str, Ride] = {}                      # ⑧ symbol → the event ride running on it
        self.rides_done: list[Ride] = []
        self._ssr: set[str] = set()                           # ⑧ symbols under the short-sale rule
        self._last_pf = None                                  # ⑧ latest portfolio seen by on_tick
        # ⑨ Session state that must survive a restart (team/state/<seat>.session.json):
        # the venue never re-sends SSR_ON / TRADING_HALT to a bot that reconnects.
        self._opens: dict[str, float] = {}                    # symbol → venue mark at the session open
        self._halt_until: dict[str, float] = {}               # symbol → epoch when its halt auto-resumes
        self._ssr_pct = SSR_TRIGGER_PCT
        self._micro: dict[str, float] = {}                    # symbol → venue microprice (BookSnapshot)
        self._cooldown_until = 0.0                            # RATE_LIMITED → pause all sends until then
        self._seq = 0                                         # order sequence number (ties ACKs to orders)
        self._mid_hist: dict[str, collections.deque] = {}     # ⑩ symbol → (t, mid), last ~4 s (O(1) append)
        self.flash_stats = {"seen": 0, "answered": 0, "faded": 0}
        self._flash_pings: list[Ride] = []                    # ⑩ flash answers on a symbol a ride owns
        self._ttl = INFLIGHT_TTL_S                            # no-answer timeout; _Bot widens it to 3 × p90 latency
        self._state_dirty = False
        # ⑪ The risk layer. Its clock is the bot's clock, so tests that freeze `now` freeze it too.
        self.risk = RiskManager(
            RiskLimits.from_env(max_position=SEAT_POSITION_CAP, venue_limit=VENUE_POSITION_LIMIT),
            seat=_config.TEAM_ID, clock=lambda: self.now())
        self._risk_logged: dict[tuple[str, str], float] = {}
        # ⑫ finale: news + desk tells
        self.news = None
        if NEWS_ON:
            try:
                from team.seat4.news_model import NewsModel
                self.news = NewsModel()
            except (OSError, ValueError, KeyError) as exc:
                logging.error("NEWS model unavailable (%s) — headlines will be ignored", exc)
        self.tells = TellDetector()
        self._news_orders: list[tuple[str, int, float, str]] = []   # (symbol, side, heard at, headline id)
        self._tell_orders: list[Tell] = []
        self._locks: dict[str, tuple[int, float, str]] = {}          # symbol → (side, until, source)
        self._tell_last: dict[str, float] = {}
        self._tell_times: collections.deque = collections.deque()
        self._tell_syms: set[str] | None = None
        self.finale_stats = collections.Counter()
        self._held_logged: set[tuple[str, float]] = set()

    # ------------------------------------------------------------------
    # ⑨ Restart-proof session state
    # ------------------------------------------------------------------

    def is_ssr(self, sym: str) -> bool:
        """SSR_ON seen, or the mark is (nearly) SSR_TRIGGER_PCT under the session open."""
        if sym in self._ssr:
            return True
        o, ref = self._opens.get(sym), self._refs.get(sym)
        return bool(o and ref and ref <= o * (1 - self._ssr_pct + SSR_MARGIN))

    def session_state(self) -> dict:
        return {"opens": self._opens, "ssr": sorted(self._ssr),
                "halt_until": self._halt_until, "ssr_pct": self._ssr_pct,
                "market_halt": self._market_halt, "saved": time.time()}

    def load_session_state(self, d: dict) -> None:
        now = time.time()
        self._opens = {k: float(v) for k, v in (d.get("opens") or {}).items()}
        self._ssr = set(d.get("ssr") or ())
        self._ssr_pct = float(d.get("ssr_pct") or self._ssr_pct)
        self._halt_until = {k: float(v) for k, v in (d.get("halt_until") or {}).items() if float(v) > now}
        self._halted = set(self._halt_until)
        self._market_halt = bool(d.get("market_halt"))      # ⑪ the venue never re-sends MARKET_HALT
        if self._ssr or self._halted:
            logging.info("SESSION STATE restored: ssr=%s halted=%s", sorted(self._ssr), sorted(self._halted))

    def on_real_open(self) -> None:
        """A new trading day: the venue clears SSR and re-bases every symbol."""
        self._ssr.clear()
        self._halt_until.clear()
        self._opens = {}            # filled from the first BookSnapshot per symbol after the open
        self._state_dirty = True

    def _expire_halts(self) -> None:
        """A halt whose resume time passed while we were away (no TRADING_RESUMED seen)."""
        now = self.now()
        if self._market_halt and not self.risk.halts.market_halt and self.risk.halts.market_resumed_at:
            self._market_halt = False                    # ⑪ the risk layer saw it expire
            logging.warning("MARKET_HALT expired while away — resuming")
        for sym in [s for s, t in self._halt_until.items() if t + 5 < now]:
            self._halt_until.pop(sym)
            if sym in self._halted:
                self._on_resume("TRADING_RESUMED", {"symbol": sym})

    # ------------------------------------------------------------------
    # ⑧ Week 6 event rider
    # ------------------------------------------------------------------

    def _start_rides(self, pct: float, affected, market_wide: bool,
                     risk_frac: float | None = None) -> None:
        """One Ride per affected symbol, in the direction of the announced move.
        risk_frac overrides the per-symbol size (a multi-symbol SHOCK passes its share)."""
        floor = max(RIDE_MIN_PCT, RIDE_FEE_MULT * self.taker / RIDE_CAPTURE)
        if abs(pct) < floor:
            logging.info("RIDE skip: |pct| %.2f%% below %.2f%% (taker %.1f bps)",
                         pct * 100, floor * 100, self.taker * 1e4)
            return
        if self._margin_called or self._rejects >= REJECT_BUDGET:
            logging.warning("RIDE skip: margin call / reject budget — no new risk")
            return
        syms = [s for s in affected if self._mids.get(s) and s not in self.risk.flat_symbols]
        if not syms:
            return
        pf = self._last_pf or self._portfolio
        frac = risk_frac if risk_frac is not None else (
            RIDE_RISK_MARKET / len(syms) if market_wide else RIDE_RISK_SINGLE)
        for sym in syms:
            pos = int(pf.positions.get(sym, 0)) if pf else 0
            old = self.rides.get(sym)
            pos0 = old.pos0 if old else pos            # newer news supersedes; keep the original anchor
            self.rides[sym] = Ride(sym, 1 if pct > 0 else -1, self._mids[sym], pct,
                                   self.now(), pos0, frac)
            logging.info("RIDE %s %s pct %+.2f%% pre %.2f pos0 %+d", sym,
                         "LONG" if pct > 0 else "SHORT", pct * 100, self._mids[sym], pos0)

    # ------------------------------------------------------------------
    # ⑩ Week 7 flashes
    # ------------------------------------------------------------------

    def _pre_mid(self, sym: str) -> float | None:
        """The mid ~FLASH_PRE_LOOKBACK_S before now (bounded scan of a ≤40-entry deque)."""
        h = self._mid_hist.get(sym)
        if not h:
            return self._mids.get(sym)
        cut = self.now() - FLASH_PRE_LOOKBACK_S
        for t, m in reversed(h):
            if t <= cut:
                return m
        return h[0][1]

    def _start_flash(self, data: dict) -> None:
        sym, pct = data.get("symbol"), data.get("pct")
        if not sym or pct is None:
            return
        self.flash_stats["seen"] += 1
        pct = float(pct)
        pre = self._pre_mid(sym)
        if not pre:
            logging.warning("FLASH %s %+.2f%%: never saw this book — cannot answer", sym, pct * 100)
            return
        edge = FLASH_CAPTURE * abs(pct) - 2 * self.taker
        fade = (FLASH_ON and edge > FLASH_EDGE_MIN and sym not in self.rides
                and not self._margin_called and self._rejects < REJECT_BUDGET
                and sym not in self._blocked)
        pf = self._last_pf or self._portfolio
        pos = int(pf.positions.get(sym, 0)) if pf else 0
        hold = max(1.5, float(data.get("revert_ticks") or 2) * 1.0 + 0.5)
        if sym in self.rides and self.rides[sym].kind == "event":
            fade = False                     # an event trade owns this symbol: just answer
        r = Ride(sym, -1 if pct > 0 else 1, pre, pct, self.now(), pos, 0.0,
                 kind="flash", hold_s=hold, fade=fade)
        if not fade and sym in self.rides:
            self._flash_pings.append(r)      # answer without disturbing the running ride
        else:
            self.rides[sym] = r
        logging.info("FLASH %s %+.2f%% pre %.2f → %s (edge %+.2f%% after 2×%.1f bps)",
                     sym, pct * 100, pre, "FADE" if fade else "answer only",
                     edge * 100, self.taker * 1e4)

    def _ping(self, r: "Ride", market):
        """One 1-share IOC that cannot fill: it answers the flash and costs nothing."""
        bid = market.best_bid(r.symbol)
        ref = bid or self._mids.get(r.symbol) or r.pre
        if not ref:
            return None
        return Signal(symbol=r.symbol, side="buy", quantity=1,
                      price=round(ref * (1 - FLASH_PING_DISCOUNT), 2))

    def _flash_step(self, r: "Ride", market, pf):
        """enter (one IOC) → hold (until the jump has walked back) → exit (shared code)."""
        sym, age = r.symbol, self.now() - r.t0
        pos = int(pf.positions.get(sym, 0))
        if r.state == "enter":
            r.state = "hold"
            self.flash_stats["answered"] += 1
            if not r.fade:
                r.state = "done"
                return self._ping(r, market)
            limit = r.pre * (1 + FLASH_ENTRY_FRAC * r.pct)   # sell ≥ / buy ≤ half the jump
            side = "sell" if r.pct > 0 else "buy"
            qty = min(FLASH_QTY, SEAT_POSITION_CAP)
            if side == "sell" and (self.is_ssr(sym) or not SHORTS_ALLOWED):
                qty = min(qty, max(pos, 0))
            if side == "buy":
                qty = min(qty, int(pf.cash / (limit * 1.004)) if limit > 0 else 0)
            if qty <= 0:
                r.state = "done"
                return self._ping(r, market)
            self.flash_stats["faded"] += 1
            return Signal(symbol=sym, side=side, quantity=qty, price=round(limit, 2))
        if r.state == "hold":
            if pos == r.pos0 and sym not in self._inflight and age >= 1.0:
                r.state = "done"             # the fade IOC did not fill: nothing to undo
                return None
            if pos == r.pos0:
                return None
            if age >= r.hold_s or age >= FLASH_MAX_HOLD_S:
                r.state = "exit"
                logging.info("FLASH %s exit after %.1fs (pos %+d → %+d)", sym, age, pos, r.pos0)
        return None                          # exit is handled by _ride_step's shared block

    def _ride_target(self, r: "Ride", pf, nw: float) -> int:
        shares = int(r.risk_frac * nw / r.pre) if r.pre > 0 else 0
        shares = min(shares, SEAT_POSITION_CAP, VENUE_POSITION_LIMIT)
        if r.dir < 0 and not SHORTS_ALLOWED:
            shares = 0
        return r.dir * shares

    def _ride_step(self, r: "Ride", market, pf, nw: float):
        sym = r.symbol
        if self._market_halt or sym in self._halted:
            r.halted_seen = True
            r.resumed_at = None
            return None
        bot = getattr(self, "_bot", None)
        if bot is not None and bot.entry_pending(sym):
            return None
        bid, ask = market.best_bid(sym), market.best_ask(sym)
        pos = int(pf.positions.get(sym, 0))
        age = self.now() - r.t0
        a = abs(r.pct)

        if r.kind == "flash" and r.state in ("enter", "hold"):
            sig = self._flash_step(r, market, pf)
            if r.state != "exit":
                return sig

        if r.state == "enter":
            if r.target is None:
                r.target = self._ride_target(r, pf, nw)
            need = r.target - pos
            limit = r.pre * (1 + r.dir * RIDE_ENTRY_FRAC * a)
            touch = ask if r.dir > 0 else bid
            beyond = touch is not None and (touch > limit if r.dir > 0 else touch < limit)
            if need * r.dir <= 0 or age > RIDE_ENTRY_WINDOW_S or beyond or sym in self._blocked:
                r.state = "hold"
            else:
                qty = min(abs(need), RIDE_MAX_CHUNK)
                if r.dir > 0:
                    qty = min(qty, int(pf.cash / (limit * 1.004)) if limit > 0 else 0)
                    side = "buy"
                else:
                    if self.is_ssr(sym) or not SHORTS_ALLOWED:
                        qty = min(qty, max(pos, 0))     # SSR: may still sell what we own
                    side = "sell"
                if qty > 0:
                    return Signal(symbol=sym, side=side, quantity=qty, price=round(limit, 2))
                return None

        if r.state == "hold":
            if pos == r.pos0:
                r.state = "done"
                return None
            ex = self._exit_mark(sym, r.dir, bid, ask)
            if age < RIDE_MIN_HOLD_S and not r.halted_seen:
                return None                             # entry fills still arriving; ignore phantom quotes
            if r.halted_seen:
                # The ramp ran during the halt. Right at the resume the book still holds
                # stale pre-halt quotes (live test: 22.7 vs 23.3 one second later) — give
                # it RIDE_RESUME_WAIT_S to reprice unless the take-profit is already there.
                if r.resumed_at is None:
                    r.resumed_at = self.now()
                move = r.dir * (ex / r.pre - 1) if ex else float("-inf")
                if self.now() - r.resumed_at < RIDE_RESUME_WAIT_S and move < RIDE_TP_FRAC * a:
                    return None
                r.state = "exit"
                logging.info("RIDE %s exit (after halt): move %+.2f%%", sym, move * 100)
            else:
                if not ex:
                    return None
                move = r.dir * (ex / r.pre - 1)
                r.best = max(r.best, move)
                why = ("take-profit" if move >= RIDE_TP_FRAC * a else
                       "stop" if move <= -RIDE_STOP_FRAC * a else
                       "trail" if age >= RIDE_ARM_TRAIL_S and r.best > 0
                       and r.best - move >= RIDE_TRAIL_FRAC * a else
                       "time" if age >= RIDE_TIME_STOP_S else None)
                if why is None:
                    return None
                r.state = "exit"
                logging.info("RIDE %s exit (%s): move %+.2f%% best %+.2f%%",
                             sym, why, move * 100, r.best * 100)

        if r.state == "exit":
            need = r.pos0 - pos
            if need == 0:
                r.state = "done"
                return None
            qty = min(abs(need), RIDE_MAX_CHUNK)
            # Cap base: during a ramp the venue mark LEADS the book by 2–3% (tapes), so a
            # cap on the mark alone strands the exit; the last two-sided mid alone can sit
            # next to a stale far quote. Use the more permissive of the two.
            ref = self._micro.get(sym) or self._refs.get(sym)
            mid = self._mids.get(sym)
            if need > 0:
                if not ask:
                    return None
                px = ask * (1 + RIDE_EXIT_SLIP)
                base = max(x for x in (ref, mid) if x) if (ref or mid) else None
                if base:
                    px = min(px, base * (1 + EXIT_CAP))  # never chase a stale far ask
                qty = min(qty, int(pf.cash / (px * 1.004)))
                return Signal(symbol=sym, side="buy", quantity=qty, price=round(px, 2)) if qty > 0 else None
            if not bid:
                return None
            px = bid * (1 - RIDE_EXIT_SLIP)
            base = min(x for x in (ref, mid) if x) if (ref or mid) else None
            if base:
                px = max(px, base * (1 - EXIT_CAP))
            return Signal(symbol=sym, side="sell", quantity=qty, price=round(px, 2))
        return None

    def _exit_mark(self, sym: str, d: int, bid, ask):
        """The price we would exit at, never better than the venue mark allows.

        Nov 6 live: MSFT showed a bid +6% and AMZN an ask −3.65% that nobody filled —
        stale/phantom touches fired the take-profit. Selling (long exit) we take the
        lower of bid and mark×(1+tol); buying back (short exit) the higher of ask and
        mark×(1−tol). Conservative: it can only delay an exit, never invent profit."""
        touch = bid if d > 0 else ask
        ref = self._micro.get(sym) or self._refs.get(sym)
        if not touch or not ref:
            return touch
        return min(touch, ref * (1 + PHANTOM_TOL)) if d > 0 else max(touch, ref * (1 - PHANTOM_TOL))

    def _revive_late_fills(self, pf) -> None:
        """A fill that arrives after its ride ended (answer slower than the in-flight
        timeout) leaves an orphan position: re-open the ride in 'exit' to flatten it.
        Backtest at 4 s latency: 9 orphan shorts were left open for the rest of the day."""
        now = self.now()
        for r in reversed(self.rides_done[-30:]):
            if (r.done_at is None or now - r.done_at > RIDE_LATE_FILL_S
                    or r.symbol in self.rides or r.symbol in self._inflight):
                continue
            if int(pf.positions.get(r.symbol, 0)) != r.pos0:
                r.state, r.done_at = "exit", None
                self.rides_done.remove(r)
                self.rides[r.symbol] = r
                logging.warning("RIDE %s late fill: position %+d vs pos0 %+d — flattening",
                                r.symbol, int(pf.positions.get(r.symbol, 0)), r.pos0)

    def signals(self, market, portfolio) -> list:
        """Every order this pass, after the risk layer:

        1. the exits the stops / kill switch want (they own their symbols this pass),
        2. the strategy's orders, each checked against the pre-trade limits and clipped
           or dropped HERE — an order that would breach a limit is never emitted."""
        bot = getattr(self, "_bot", None)
        if bot is not None and (bot._resync or bot._first_book):
            return []
        exits = self._risk_exits(market, portfolio)
        owned = {s.symbol for s in exits}
        out = []
        for sig in self._finale_signals(market, portfolio, owned):   # ⑫ news first, then tells (risk-checked)
            out.append(sig)
            owned.add(sig.symbol)
        for sig in self._strategy_signals(market, portfolio):
            if sig.symbol in owned or sig.symbol in self.risk.flat_symbols:
                continue
            if self._against_lock(sig):
                continue
            d = self.risk_check(sig, market, portfolio)
            if d.qty > 0:
                out.append(sig if d.qty == sig.quantity else sig.model_copy(update={"quantity": d.qty}))
        return exits + out

    # ── ⑫ Finale: NEWS tape and the house desk's tells ─────────────────────

    def _against_lock(self, sig: Signal) -> bool:
        """True if `sig` would trade against a live news/tell view on its symbol."""
        lock = self._locks.get(sig.symbol)
        if not lock or self.now() >= lock[1]:
            return False
        if (1 if sig.side == "buy" else -1) == lock[0]:
            return False
        key = (sig.symbol, lock[1])
        if key not in self._held_logged:
            self._held_logged.add(key)
            self.finale_stats["held_against_" + lock[2]] += 1
        return True

    def _lock(self, symbol: str, side: int, seconds: float, source: str) -> None:
        cur = self._locks.get(symbol)
        if cur and self.now() < cur[1] and cur[2] == "news" and source != "news":
            return                                    # a headline's view outranks a tell's
        self._locks[symbol] = (side, self.now() + seconds, source)

    def _signal_order(self, market, symbol: str, side: int, notional: float) -> Signal | None:
        """A small marketable IOC in `side` direction; 1 share when fees are high."""
        bid, ask = market.best_bid(symbol), market.best_ask(symbol)
        touch = ask if side > 0 else bid
        slip = SIGNAL_SLIP
        if not touch:
            # An empty side (thin book, just after a resume): the grade is the order's
            # direction, so still send it, priced off the venue mark well inside the LULD band.
            touch, slip = self._refs.get(symbol) or self._mids.get(symbol), SIGNAL_EMPTY_BOOK_SLIP
            if not touch:
                return None
        qty = 1 if self.taker > SIGNAL_DEAR_FEE else max(1, min(50, int(notional / touch)))
        px = touch * (1 + slip) if side > 0 else touch * (1 - slip)
        return Signal(symbol=symbol, side="buy" if side > 0 else "sell", quantity=qty, price=round(px, 2))

    def on_news(self, data: dict, message: str) -> None:
        """A NEWS session event: score it now, trade on the next pass (on_event cannot send)."""
        sym = data.get("symbol")
        headline = data.get("headline") or message
        self.finale_stats["news_seen"] += 1
        if not sym or not headline or self.news is None or sym in self.risk.flat_symbols:
            return
        d = self.news.decide(headline, sym)
        logging.info("NEWS %s %s → %s (model %+.2f, lexicon %+.2f, %s) · %r", data.get("id", "?"), sym,
                     {1: "BUY", -1: "SELL", 0: "no trade"}[d.side], d.model_score, d.lexicon_score,
                     d.reason, headline[:100])
        if d.side:
            self.finale_stats["news_directional"] += 1
            self._news_orders.append((sym, d.side, self.now(), str(data.get("id", ""))))
            self._lock(sym, d.side, NEWS_LOCK_S, "news")

    def on_desk_print(self, symbol: str, desk_side: int, quantity: int) -> None:
        """One house-desk print (from every TradeExecution on the venue)."""
        if TELLS_ON and symbol not in self.risk.flat_symbols:
            self.tells.on_desk_print(symbol, desk_side, quantity, self.now())

    def _tell_symbols(self, market) -> set[str]:
        """Names whose tells we trade: the N cheapest of those the desk has actually traded
        (the week-9 desk never traded INTC, the cheapest name), re-chosen as new ones appear."""
        if not TELL_SYMBOLS.startswith("auto:"):
            if self._tell_syms is None:
                self._tell_syms = {s.strip() for s in TELL_SYMBOLS.split(",") if s.strip()}
                logging.info("TELLS trading the desk's tells on %s", sorted(self._tell_syms))
            return self._tell_syms
        n = int(TELL_SYMBOLS.split(":")[1])
        seen = self.tells.symbols_seen - self.risk.flat_symbols
        mids = {s: market.mid_price(s) or self._refs.get(s) for s in seen}
        pick = set(sorted((s for s in mids if mids[s]), key=mids.get)[:n])
        if pick != self._tell_syms:
            self._tell_syms = pick
            logging.info("TELLS trading the desk's tells on %s (cheapest %d of %d names the desk trades)",
                         sorted(pick), n, len(seen))
        return pick

    def _approved(self, sig: Signal | None, market, portfolio, owned: set) -> Signal | None:
        """The order if it can go out on this pass (symbol free, risk layer agrees), else None."""
        if sig is None or sig.symbol in owned or sig.symbol in self._inflight:
            return None
        d = self.risk_check(sig, market, portfolio)
        if d.qty <= 0:
            return None
        return sig if d.qty == sig.quantity else sig.model_copy(update={"quantity": d.qty})

    def _finale_signals(self, market, portfolio, owned: set | None = None) -> list:
        """Orders for fresh headlines and readable tells. Each stays queued until on_sent()
        confirms it went on the wire (the send path can hold an order back: token bucket,
        auction, resync), and is dropped only when its TTL runs out."""
        now, out, owned = self.now(), [], set(owned or ())
        keep_news = []
        for item in self._news_orders:
            sym, side, t0, nid = item
            if now - t0 > NEWS_ORDER_TTL_S:
                self.finale_stats["news_expired"] += 1
                logging.warning("NEWS %s %s: no order could go out within %.0f s", nid, sym, NEWS_ORDER_TTL_S)
                continue
            keep_news.append(item)
            sig = self._approved(self._signal_order(market, sym, side, NEWS_NOTIONAL), market, portfolio, owned)
            if sig is not None:
                out.append(sig)
                owned.add(sym)
        self._news_orders = keep_news
        for tell in self.tells.poll(now):
            self.finale_stats["tells_readable"] += 1
            self._lock(tell.symbol, tell.direction, TELL_LOCK_S, "tell")
            self._tell_orders.append(tell)
        while self._tell_times and now - self._tell_times[0] > 3600:
            self._tell_times.popleft()
        keep = []
        for tell in self._tell_orders:
            if now - tell.seen_at > TELL_ORDER_TTL_S:
                continue                                  # too late for the desk's burst
            lock = self._locks.get(tell.symbol)
            if lock and lock[2] == "news" and now < lock[1] and lock[0] != tell.direction:
                continue                                  # a headline says otherwise
            if (tell.symbol not in self._tell_symbols(market)
                    or now - self._tell_last.get(tell.symbol, -1e9) < TELL_MIN_GAP_S
                    or len(self._tell_times) >= TELL_MAX_PER_HOUR):
                continue
            keep.append(tell)
            sig = self._approved(self._signal_order(market, tell.symbol, tell.direction, 0.0),
                                 market, portfolio, owned)
            if sig is not None:
                out.append(sig)
                owned.add(tell.symbol)
        self._tell_orders = keep
        return out

    def _finale_sent(self, sig: Signal) -> None:
        """An order really went out: settle the headline / tell it answers."""
        now, side = self.now(), (1 if sig.side == "buy" else -1)
        for i, (sym, s, t0, nid) in enumerate(self._news_orders):
            if sym == sig.symbol and s == side:
                del self._news_orders[i]
                self.finale_stats["news_orders"] += 1
                logging.info("NEWS ORDER %s %s %d %s (%.0f ms after the headline)", nid, sig.side,
                             sig.quantity, sym, (now - t0) * 1e3)
                break
        for i, tell in enumerate(self._tell_orders):
            if tell.symbol == sig.symbol and tell.direction == side:
                del self._tell_orders[i]
                self._tell_last[tell.symbol] = now
                self._tell_times.append(now)
                self.finale_stats["tell_orders"] += 1
                logging.info("TELL desk %s %d %s → %s %d (%.0f ms after)", "bought" if tell.desk_side > 0
                             else "sold", tell.quantity, tell.symbol, sig.side, sig.quantity,
                             (now - tell.seen_at) * 1e3)
                break

    def risk_check(self, sig: Signal, market, portfolio, pending: dict | None = None) -> Decision:
        """⑪ One order through RiskManager.check_order, with our view of the book."""
        if pending is None:
            pending = {s: (f[1] if f[0] == "buy" else -f[1]) for s, f in self._inflight.items()}
        marks = dict(self._mids)
        marks.update({k: v for k, v in self._refs.items() if v})
        bot = getattr(self, "_bot", None)
        age = bot.book_age(sig.symbol) if bot is not None else None
        d = self.risk.check_order(sig.symbol, sig.side, int(sig.quantity), float(sig.price),
                                  portfolio.positions, marks, _nw(portfolio, market),
                                  market.best_bid(sig.symbol), market.best_ask(sig.symbol), pending,
                                  book_age=age)
        if d.reason and d.qty < sig.quantity:
            key, now = (sig.symbol, d.reason), self.now()
            if now - self._risk_logged.get(key, -1e9) >= RISK_LOG_EVERY_S:
                self._risk_logged[key] = now
                logging.warning("RISK %s %s %s %d → %d (%s)", "BLOCK" if d.qty == 0 else "CLIP",
                                sig.side, sig.symbol, sig.quantity, d.qty, d.reason)
        return d

    def _risk_exits(self, market, portfolio) -> list:
        """⑪ Orders that bring stopped / flattened strategy positions back to flat.
        A stop takes the symbol over from any ride on it, so the two never fight."""
        out = []
        for sym, d in self.risk.forced_exits().items():
            if sym in self._inflight:
                continue
            r = self.rides.pop(sym, None)
            if r is not None:
                r.state, r.done_at = "done", self.now()
                self.rides_done.append(r)
                logging.warning("RIDE %s handed to the risk layer (stop / flatten)", sym)
            ref = self._refs.get(sym) or self._mids.get(sym)
            touch = market.best_ask(sym) if d > 0 else market.best_bid(sym)
            base = touch or ref
            if not base:
                continue
            if d > 0:
                px = base * (1 + RIDE_EXIT_SLIP)
                px = min(px, ref * (1 + STOP_EXIT_CAP)) if ref else px
            else:
                px = base * (1 - RIDE_EXIT_SLIP)
                px = max(px, ref * (1 - STOP_EXIT_CAP)) if ref else px
            sig = Signal(symbol=sym, side="buy" if d > 0 else "sell",
                         quantity=min(abs(d), RIDE_MAX_CHUNK), price=round(px, 2))
            if self.risk_check(sig, market, portfolio).qty > 0:   # halts still apply
                out.append(sig)
        return out

    def _strategy_signals(self, market, portfolio) -> list:
        """Every order the strategy wants this pass: one per riding symbol, else the old one-signal logic."""
        self._expire_halts()
        if self.now() < self._cooldown_until:
            return []                                   # RATE_LIMITED: let the venue's bucket refill
        self._last_pf = portfolio
        base = self.on_tick(market, portfolio)          # updates mids, in-flight, parent plans
        now = self.now()
        for sym, m in self._mids.items():               # ⑩ O(symbols): ~4 s of mids for FLASH "pre"
            h = self._mid_hist.get(sym)
            if h is None:
                h = self._mid_hist[sym] = collections.deque(maxlen=40)
            if not h or h[-1][1] != m or now - h[-1][0] > 0.5:
                h.append((now, m))
        pings = []
        while self._flash_pings:
            r = self._flash_pings.pop()
            self.flash_stats["answered"] += 1
            sig = self._ping(r, market)
            if sig:
                pings.append(sig)
        if not self.rides:
            return pings + ([base] if base else [])
        nw = _nw(portfolio, market)
        out = []
        self._revive_late_fills(portfolio)
        for sym, r in list(self.rides.items()):
            if sym in self._inflight:
                continue
            sig = self._ride_step(r, market, portfolio, nw)
            if r.state == "done":
                r.done_at = self.now()
                self.rides_done.append(self.rides.pop(sym))
            if sig is not None:
                out.append(sig)
            if len(out) >= RIDE_MAX_ORDERS:
                break
        if base and base.symbol not in self.rides and all(s.symbol != base.symbol for s in out):
            out.append(base)
        return pings + out

    # ------------------------------------------------------------------
    # Exchange events
    # ------------------------------------------------------------------

    def on_ipo(self, symbol: str, lo: float, hi: float, shares: int, data: dict):
        """IPO book opened. Return (quantity, max_price), or None to pass.
        Called once when the book opens (and again after a reconnect; a new
        indication replaces the old one).

        - Price: hi keeps the bid eligible at any offer within the range.
          Allocation still depends on demand and available cash; a positive
          allocation is not guaranteed.
        - Size: what this seat can still hold under its cap. Allocated shares
          skip the exchange's position check, but every later order (sells
          included) must respect the team limit, so never bid above the cap.
        """
        pf = self._portfolio
        pos = int(pf.positions.get(symbol, 0)) if pf else 0
        px = hi
        if W6_RIDE:
            px = lo if IPO_BID_AT == "lo" else hi if IPO_BID_AT == "hi" else float(IPO_BID_AT)
            px = min(max(px, lo), hi)
            shares = min(shares, IPO_BID_QTY)
        qty = min(SEAT_POSITION_CAP - max(pos, 0), shares)    # room left under the cap, at most the deal size
        if pf and px > 0:
            qty = min(qty, int(pf.cash * IPO_CASH_BUFFER // px))   # shares our cash can pay for
        if qty <= 0:
            logging.info("IPO %s: no room under the %d-share seat cap — passing",
                         symbol, SEAT_POSITION_CAP)
            return None
        logging.info("IPO %s: indicating %d up to $%.2f (range $%.2f–%.2f, %d offered)",
                     symbol, qty, px, lo, hi, shares)
        return qty, px

    def on_event(self, event: str, message: str, data: dict) -> None:
        """Market news arrives here (CALENDAR_EVENT, SHOCK, DIVIDEND, IPO_* …).
        The parent only handles CALENDAR_EVENT; we do our part first."""
        # An event that names symbols → remember it for the ② reaction guarantee
        if data.get("tick") is not None:
            self._venue_tick = int(data["tick"])
        if event in ("CALENDAR_EVENT", "SHOCK") and data.get("affected"):
            self._unanswered.append((self._venue_tick, set(data["affected"])))
        # ⑦ Halts: an order on a halted symbol is rejected, so stop sending them.
        if event in HALT_EVENTS:
            self._on_halt(event, data)
            return
        if event in RESUME_EVENTS:
            self._on_resume(event, data)
            return
        if event == "MARGIN_CALL" and DERISK_ON_MARGIN_CALL:
            self._margin_called = True
            logging.warning("MARGIN_CALL: margin_ratio=%s call=%s — no new plans until it clears",
                            data.get("margin_ratio"), data.get("call_ratio"))
        elif event == "LIQUIDATION":
            logging.error("LIQUIDATED by the venue: net_worth=%s", data.get("net_worth"))
        # Remember the latest ramp shape; SHOCK needs it
        if event == "CALENDAR_EVENT":
            self.ramp_ticks = int(data.get("ramp_ticks") or self.ramp_ticks)
            self.overshoot = float(data.get("overshoot") or self.overshoot)
        if event == "SSR_ON" and data.get("symbol"):
            self._ssr.add(data["symbol"])
            self._state_dirty = True
        elif event == "SSR_OFF" and data.get("symbol"):
            self._ssr.discard(data["symbol"])
            self._state_dirty = True
        elif event == "IPO_LISTED" and data.get("symbol"):
            # A listing re-bases the SSR baseline at the offer (server: session_open = offer)
            offer = data.get("offer_price")
            if offer:
                self._opens[data["symbol"]] = float(offer)
                self._state_dirty = True
        if event == "NEWS":
            self.on_news(data, message)                # ⑫ finale headline
            return
        if event == "FLASH":
            self._start_flash(data)
            return
        if W6_RIDE and event == "CALENDAR_EVENT" and data.get("pct") is not None:
            self._start_rides(float(data["pct"]), data.get("affected") or [],
                              bool(data.get("market_wide")))
            return                 # ⑧ the rider owns calendar events; the parent never sees them
        if event == "SHOCK":
            self._on_shock(data)   # we translate SHOCK ourselves; the parent never sees it
            return
        super().on_event(event, message, data)

    def on_reject(self, code: str, symbol: str | None = None) -> None:
        """A reject came back for `symbol` (matched by _Bot from its FIFO of
        unanswered orders; None = could not tell).

        Only that symbol is blocked from new entries — Nov 6 live, blocking every
        in-flight symbol on one TSLA reject killed 10 of 12 econ-print entries.
        Without a block the reaction guarantee re-sends next tick and one bad
        symbol becomes a reject loop (course rule: fewer than 10 rejects)."""
        self._rejects += 1
        syms = [symbol] if symbol else list(self._inflight)
        if code == "RATE_LIMITED":
            # Not the symbol's fault: pause everything, block nothing.
            self._cooldown_until = self.now() + RATE_LIMIT_COOLDOWN_S
        else:
            for sym in syms:
                self._unanswered = [(t, s) for t, s in self._unanswered if sym not in s]
                self._blocked.add(sym)
                if code == "SSR_RESTRICTED":
                    self._ssr.add(sym)
                    self._state_dirty = True
        for sym in syms:
            self._inflight.pop(sym, None)   # don't wait out INFLIGHT_TTL_S on a dead order
        if self._rejects >= REJECT_BUDGET:
            logging.error("REJECT BUDGET %d reached [%s] — exits only from here",
                          REJECT_BUDGET, code)

    def _on_halt(self, event: str, data: dict) -> None:
        """A halted symbol accepts no orders. Remember which, and stay out."""
        if event == "MARKET_HALT":
            self._market_halt = True
            self.risk.on_halt(None, float(data["duration"]) if data.get("duration") else None)
            logging.warning("MARKET_HALT level=%s (%s) — holding all orders",
                            data.get("level"), data.get("reason"))
            return
        sym = data.get("symbol")
        if sym:
            self._halted.add(sym)
            until = data.get("resume_at") or (self.now() + float(data.get("duration") or 300))
            self._halt_until[sym] = float(until)
            self.risk.on_halt(sym, max(0.0, float(until) - self.now()))
            self._state_dirty = True
            logging.warning("TRADING_HALT %s (%s) — holding orders on it", sym, data.get("reason"))

    def _on_resume(self, event: str, data: dict) -> None:
        """Trading is back. Re-arm the reaction guarantee so activity resumes
        on the symbol we were holding orders on (course rule: activity must
        resume after TRADING_RESUMED). Back-dating the tick makes _react fire
        on the next tick instead of waiting REACT_AFTER_TICKS again."""
        if event == "MARKET_RESUMED":
            self._market_halt = False
            self.risk.on_resume(None)
            syms = set(data.get("symbols") or ()) or set(self._halted)
        else:
            syms = {data["symbol"]} if data.get("symbol") else set()
        for s in syms:
            self.risk.on_resume(s)       # ⑪ the risk layer holds every order for its resume grace
        self._halted -= syms
        for s in syms:
            self._halt_until.pop(s, None)
        self._state_dirty = True
        self._blocked -= syms           # the halt was the reason, not the symbol
        if syms:
            self._unanswered.append((self._venue_tick - REACT_AFTER_TICKS, set(syms)))
            logging.warning("%s %s — resuming activity", event, ",".join(sorted(syms)))

    def _on_shock(self, data: dict) -> None:
        """Turn a SHOCK (target prices, no pct) into one CALENDAR_EVENT per symbol,
        so the parent's RIDE/FADE logic runs unchanged.

        The exchange walks the fair price to the target, so pct = target / fair − 1.
        The book mid can sit far from the fair price, so ref_price comes first
        and the mid is only a fallback.
        """
        targets = data.get("prices") or {}             # symbol → target price
        affected = data.get("affected") or []
        # ⑪ A SHOCK on several symbols is a market-wide move: split the market budget
        # across them. (Phase 3 stress run: sized as N single-name events it asked for
        # 11 × 0.30 = 3.3× net worth, and only the net-notional limit stopped it.)
        share = RIDE_RISK_MARKET / len(affected) if len(affected) > 1 else None
        for sym in affected:
            pre = self._refs.get(sym) or self._mids.get(sym)
            target = targets.get(sym)
            if not pre or not target or sym in self.plans:
                continue    # unseen symbol / no target / a plan already running → skip
            pct = float(target) / pre - 1.0
            if abs(pct) > MAX_SHOCK_PCT:
                continue
            if W6_RIDE:
                self._start_rides(pct, [sym], False, risk_frac=share)
                continue
            super().on_event("CALENDAR_EVENT", "", {
                "pct": pct, "ramp_ticks": self.ramp_ticks,
                "overshoot": self.overshoot, "affected": [sym],
            })

    # ------------------------------------------------------------------
    # Per-tick decision
    # ------------------------------------------------------------------

    def on_tick(self, market, portfolio):
        """Called every tick. Return at most one Signal, or None to sit out."""
        bot = getattr(self, "_bot", None)
        if bot is not None and (
            bot._resync or bot._first_book
        ):
            return None
        now = self.now()
        # 1. An order is over ACK_GRACE_S after its ACK (its IOC fills follow the ACK at once);
        #    with no answer at all, give up after INFLIGHT_TTL_S
        self._inflight = {s: f for s, f in self._inflight.items()
                          if (now - f[3] < ACK_GRACE_S if f[3] is not None
                              else now - f[2] < self._ttl)}
        # 2. Correct the parent's count: in the derisk (sell-down) phase it uses core_sent as
        #    "shares sent to sell", but an IOC may not fill, so count only what actually sold
        #    plus what is still in flight
        for sym, p in self.plans.items():
            if p.state == "derisk":
                f = self._inflight.get(sym)
                p.core_sent = p.core_sold + (f[1] if f and f[0] == "sell" else 0)
        # 3. Ask the parent's strategy first; if it has nothing, check the ② reaction guarantee
        sig = super().on_tick(market, portfolio) or self._react(market, portfolio)
        # 4. An order for this symbol is still in flight → wait for its fill (never double-send)
        if sig is None or sig.symbol in self._inflight:
            return None
        return sig

    def _step(self, plan, market, portfolio, nw, halted):
        bot = getattr(self, "_bot", None)
        if bot is not None and bot.entry_pending(plan.symbol):
            return None, 0.0
        if self._market_halt or plan.symbol in self._halted:
            return None, 0.0            # ⑦ halted: an order here is a guaranteed reject
        # ⑦ A margin call acts like the parent's drawdown kill switch: existing
        # plans keep winding down, no new risk goes on.
        return super()._step(plan, market, portfolio, nw,
                             halted or self._margin_called
                             or self._rejects >= REJECT_BUDGET)

    def _size(self, sym: str, px: float, nw: float, pos: int) -> int:
        """The parent's size, capped so the seat never exceeds its share of the team limit."""
        return max(0, min(super()._size(sym, px, nw, pos), SEAT_POSITION_CAP - max(pos, 0)))

    def _react(self, market, portfolio):
        """② A 1-share bid well under the market for an event nothing else answered
        within REACT_AFTER_TICKS venue ticks."""
        now = self._venue_tick
        for t, syms in self._unanswered:
            if now - t < REACT_AFTER_TICKS:
                continue                    # too early: the parent may still trade it
            for sym in sorted(syms - self.risk.flat_symbols):
                bot = getattr(self, "_bot", None)
                if bot is not None and bot.entry_pending(sym):
                    continue
                if self._market_halt or sym in self._halted:
                    continue            # ⑦ still halted — wait for the resume
                if sym in self._blocked or self._rejects >= REJECT_BUDGET:
                    continue            # ⑦ this symbol already cost us a reject
                ref = market.best_bid(sym) or self._mids.get(sym)
                if ref and portfolio.can_buy(sym, 1, ref):
                    return Signal(symbol=sym, side="buy", quantity=1,
                                  price=round(ref * (1 - REACT_BID_DISCOUNT), 2))
        return None

    # ------------------------------------------------------------------
    # Order callbacks (called by _Bot)
    # ------------------------------------------------------------------

    def on_sent(self, sig: Signal) -> None:
        """The order really went out → mark it in flight: [side, unfilled, sent at, acked at]."""
        self._finale_sent(sig)                      # ⑫ settle the headline / tell it answers
        self._seq += 1
        self._inflight[sig.symbol] = [sig.side, sig.quantity, self.now(), None, self._seq]

    def on_ack(self, symbol: str, seq: int | None = None) -> None:
        """The venue accepted (and, for an IOC, already matched) order `seq` on `symbol`.
        An ACK for an OLDER order (one we gave up on) must not end the current one —
        backtest at 4 s latency: that re-sent the same exit three times."""
        f = self._inflight.get(symbol)
        if f and f[3] is None and (seq is None or f[4] == seq):
            f[3] = self.now()

    def on_fill(self, side: str, symbol: str, quantity: int, price: float, fee: float = 0.0) -> None:
        """One of our orders traded (one order may fill in several pieces)."""
        super().on_fill(side, symbol, quantity, price)   # the parent updates its plan's share count
        self.risk.on_fill(side, symbol, quantity, price, fee)   # ⑪ the strategy book behind the stops
        f = self._inflight.get(symbol)
        if f and f[0] == side:
            f[1] -= quantity                 # take the filled part off the in-flight quantity
            if f[1] <= 0:
                del self._inflight[symbol]   # fully filled → this symbol may send its next order

    def on_reconnect(self) -> None:
        """New socket: orders in flight on the old one are gone (an IOC is already done)."""
        self._inflight.clear()

    def run(self) -> None:
        """Connect and trade; log to the terminal (coloured) AND to logs/<seat>_<time>.log (plain)."""
        LOG_DIR.mkdir(exist_ok=True)
        logfile = LOG_DIR / f"{_config.TEAM_ID}_{time.strftime('%Y%m%d_%H%M%S')}.log"
        plain = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
        terminal = logging.StreamHandler()
        use_colour = terminal.stream.isatty() and "NO_COLOR" not in os.environ
        terminal.setFormatter(_ColourFormatter() if use_colour else plain)
        to_file = logging.FileHandler(logfile)
        to_file.setFormatter(plain)
        logging.basicConfig(level=logging.INFO, force=True, handlers=[terminal, to_file])
        _print_startup()
        logging.info("Session log → %s", logfile)
        asyncio.run(_Bot(self).run())


class _ColourFormatter(logging.Formatter):
    """Terminal-only colours: the level, plus the tag that starts each of our lines."""

    LEVELS = {"DEBUG": "2", "INFO": "32", "WARNING": "33", "ERROR": "31", "CRITICAL": "1;31"}
    TAGS = {
        "TICK": "36", "BOOKS": "1;34", "FILL": "1;35", "Order": "35", "ACK": "2",
        "CONNECT": "1;32", "RESYNC": "32", "RECONCILE": "1;32", "SESSION": "1;36",
        "DISCONNECT": "1;31", "RECONNECT": "33", "INDUCED": "1;33", "REJECT": "1;31",
        "IPO": "1;36", "Session": "33",
    }

    def __init__(self) -> None:
        super().__init__("%(message)s")

    def format(self, record: logging.LogRecord) -> str:
        body = super().format(record)                 # message (+ traceback, if any)
        tag, sep, rest = body.partition(" ")
        colour = self.TAGS.get(tag.rstrip(":"))
        if colour:
            body = f"\033[{colour}m{tag}\033[0m{sep}{rest}"
        lvl = record.levelname
        when = self.formatTime(record, "%H:%M:%S")
        return f"\033[2m{when}\033[0m \033[{self.LEVELS.get(lvl, '0')}m{lvl:<7}\033[0m {body}"


# ---------------------------------------------------------------------------
# _Bot: the SDK plumbing, changed where it would cause a reject or lose state
# ---------------------------------------------------------------------------

class _RefMarket(MarketData):
    """SDK MarketData that also keeps the exchange's ref_price.

    The SDK drops ref_price, and it builds a fresh MarketData on every connect,
    so wrapping update_book once in __init__ is lost the moment we connect.
    """

    def __init__(self, refs: dict[str, float], micro: dict[str, float] | None = None) -> None:
        super().__init__()
        self._refs = refs
        self._micro = micro if micro is not None else {}

    def update_book(self, snapshot: BookSnapshot) -> None:
        super().update_book(snapshot)
        if snapshot.ref_price:
            self._refs[snapshot.symbol] = snapshot.ref_price
        if snapshot.microprice:
            self._micro[snapshot.symbol] = snapshot.microprice   # ⑨ the venue's own depth-weighted mid

    def update_trade(self, execution: TradeExecution) -> None:
        """⑩ O(1): the SDK re-slices a 500-element list on every print once full."""
        if not isinstance(self._recent_trades, collections.deque):
            self._recent_trades = collections.deque(self._recent_trades, maxlen=500)
        self._recent_trades.append(execution)


class _Bot(_AdaptedTraderBot):
    """The stock plumbing, changed where it would cause a reject or lose state."""

    auction = False     # True = an auction is running, send nothing

    def __init__(self, owner: MyTrader) -> None:
        super().__init__(owner)
        owner._portfolio = self.portfolio   # lets on_ipo read cash and positions
        owner._bot = self
        self._state_path = STATE_DIR / f"{_config.TEAM_ID}.json"
        self.ledger = Ledger.load(self._state_path)
        self.rejects = 0
        self._connects = 0
        self._resync = False        # next PortfolioUpdate / leaderboard row: rebuild the books from the exchange
        self._first_book = False    # next BookSnapshot: log that the book was rebuilt
        self._closing = False       # next PortfolioUpdate / leaderboard row after the close: reconcile
        self._last_row: dict | None = None   # our latest leaderboard row = what the dashboard shows
        self._unknown_tags: set[str] = set()  # message types outside the union, logged once each
        self._ipo_pending: set[str] = set()
        self._ipo_prices: dict[str, float] = {}
        self._inferred_cash_adjustments = 0.0
        self._entry_from_board: set[str] = set()   # symbols whose entry the next leaderboard row sets
        self._entry_wait_t: dict[str, float] = {}   # ⑫ when each symbol started waiting for its entry
        self._t0 = time.monotonic()
        self._dropped = False
        # ⑨ Every order gets exactly one answer (OrderAck or ErrorMsg), in send order:
        # this FIFO tells which symbol a reject belongs to, and how slow the venue is.
        self._unacked: collections.deque = collections.deque()   # (symbol, side, sent monotonic)
        self._tokens, self._tok_t = ORDER_BUCKET_CAP, time.monotonic()   # ⑩ client-side quota bucket
        self.sent = self.throttled = 0
        self._ack_lat: collections.deque = collections.deque(maxlen=200)   # seconds, send → answer
        self._event_t: float | None = None   # monotonic time of the last CALENDAR_EVENT / SHOCK
        self._session_path = STATE_DIR / f"{_config.TEAM_ID}.session.json"
        self._opens_until = 0.0              # capture open marks until then (after a real open)
        self._load_session()
        owner.risk.load()                    # ⑪ the latch, pending flatten and halts survive a restart
        self._risk_status_t = 0.0
        self._book_t: dict[str, float] = {}  # ⑪ symbol → monotonic time of its last snapshot

    # ── ⑨ Restart-proof session state + latency stats ───────────────────

    def _load_session(self) -> None:
        try:
            d = json.loads(self._session_path.read_text())
        except (OSError, ValueError):
            return
        if time.time() - float(d.get("saved", 0)) > 4 * 3600:
            return                       # yesterday's state: the venue has re-opened since
        self._owner.load_session_state(d)

    def _save_session(self) -> None:
        if not self._owner._state_dirty:
            return
        self._owner._state_dirty = False
        try:
            STATE_DIR.mkdir(exist_ok=True)
            self._session_path.write_text(json.dumps(self._owner.session_state()))
        except OSError:
            logging.exception("could not save session state")

    def _answered(self, symbol: str | None) -> tuple[str | None, int | None]:
        """Pop the oldest unanswered order (for `symbol` if given) → (symbol, seq)."""
        for i, (sym, seq, t) in enumerate(self._unacked):
            if symbol is None or sym == symbol:
                del self._unacked[i]
                self._ack_lat.append(time.monotonic() - t)
                if len(self._ack_lat) >= 5:            # no-answer timeout tracks the venue
                    xs = sorted(self._ack_lat)
                    p90 = xs[int(0.9 * (len(xs) - 1))]
                    self._owner._ttl = min(30.0, max(INFLIGHT_TTL_S, 3 * p90))
                return sym, seq
        return None, None

    def entry_pending(self, symbol: str) -> bool:
        """⑫ True while a granted/allocated symbol waits for the leaderboard's entry price,
        at most ENTRY_WAIT_S. The wait only serves the books (the exchange's avg cost); after
        it the symbol trades and the ledger keeps our mark as entry until the row catches up.
        (Local finale rehearsal: META and AMD never got a matching row and silently traded nothing.)"""
        if symbol not in self._entry_from_board:
            self._entry_wait_t.pop(symbol, None)
            return False
        t = self._entry_wait_t.setdefault(symbol, time.monotonic())
        if time.monotonic() - t < ENTRY_WAIT_S:
            return True
        self.ledger.seed_missing_entries(self._owner._refs)
        return False

    def book_age(self, symbol: str) -> float | None:
        """Seconds since the last snapshot of `symbol` (None before the first one)."""
        t = self._book_t.get(symbol)
        return None if t is None else time.monotonic() - t

    def latency_line(self) -> str:
        if not self._ack_lat:
            return "ack latency: no samples"
        xs = sorted(self._ack_lat)
        p = lambda q: xs[min(len(xs) - 1, int(q * len(xs)))]
        fs = self._owner.flash_stats
        return (f"ack latency p50 {p(0.5) * 1e3:.0f} ms · p90 {p(0.9) * 1e3:.0f} ms · "
                f"max {xs[-1] * 1e3:.0f} ms (n={len(xs)}) · unanswered {len(self._unacked)} · "
                f"sent {self.sent} · rejects {self.rejects} · held back {self.throttled} · "
                f"flashes seen {fs['seen']} answered {fs['answered']} faded {fs['faded']}")

    # ── Connection: exponential backoff + jitter ─────────────────────────

    async def run(self) -> None:
        """Connect and trade; on any drop, reconnect with exponential backoff."""
        delay = BACKOFF_MIN_S
        while True:
            up_since = time.monotonic()
            try:
                await self.connect()                            # sends the Handshake
                self._connects += 1
                self._owner.risk.on_connect()                   # ⑪ a long outage trips the kill switch
                logging.info("CONNECT #%d as %s", self._connects, _config.TEAM_ID)
                self._session_open = False                      # the exchange re-sends SESSION_OPEN to late joiners
                self.market = _RefMarket(self._owner._refs, self._owner._micro)   # stale book: rebuild
                self._owner.on_reconnect()
                self._unacked.clear()                           # answers for the old socket never come
                self._resync = self._first_book = True
                tasks = [asyncio.create_task(self.trading_loop()),
                         asyncio.create_task(self._housekeeping())]
                try:
                    await self.listen()                         # returns or raises when the socket drops
                finally:
                    for t in tasks:
                        t.cancel()
                    for t in tasks:
                        with contextlib.suppress(asyncio.CancelledError):
                            await t
                logging.warning("DISCONNECT: exchange closed the connection")
            except websockets.exceptions.ConnectionClosed as exc:
                logging.warning("DISCONNECT: %s", exc)
            except OSError as exc:
                logging.warning("DISCONNECT: cannot reach exchange (%s)", exc)
            except Exception:
                logging.exception("DISCONNECT: unexpected error")
            finally:
                if self._ws:
                    with contextlib.suppress(Exception):
                        await self._ws.close()
            self._owner.risk.on_disconnect()                    # ⑪ counted once per drop, not per retry
            if time.monotonic() - up_since > STABLE_S:
                delay = BACKOFF_MIN_S                           # that connection was healthy → restart the backoff
            wait = delay * random.uniform(0.5, 1.0)             # jitter: don't reconnect in lockstep with every bot
            logging.warning("RECONNECT in %.1fs", wait)
            await asyncio.sleep(wait)
            delay = min(delay * 2, BACKOFF_MAX_S)

    # ── Incoming: the SDK dispatcher + ack/reject logging + books ────────

    async def listen(self) -> None:
        """Typed dispatch of every frame.

        Each raw frame goes straight through the discriminated union on `type`
        (WIRE.validate_json): one call picks the model and validates every
        field — no json.loads, no dict lookups. A bad or unknown frame is
        rejected at this boundary and never reaches the trading logic.
        """
        async for raw in self._ws:
            try:
                msg = WIRE.validate_json(raw)
            except ValidationError as exc:
                err = exc.errors()[0]
                if err["type"] == "union_tag_invalid":       # a type we don't model (e.g. teacher-only)
                    tag = err.get("ctx", {}).get("tag", "?")
                    if tag not in self._unknown_tags:
                        self._unknown_tags.add(tag)
                        logging.info("Ignoring unmodelled message type %r", tag)
                else:
                    logging.warning("Malformed frame dropped: %s at %s — %s",
                                    err["type"], err.get("loc"), err.get("msg"))
                continue
            if isinstance(msg, BookSnapshot):
                self.market.update_book(msg)
                self._book_t[msg.symbol] = time.monotonic()
                if (msg.ref_price and time.monotonic() < self._opens_until
                        and msg.symbol not in self._owner._opens):
                    self._owner._opens[msg.symbol] = msg.ref_price   # first mark after the open
                    self._owner._state_dirty = True
                if self._first_book:
                    self._first_book = False
                    logging.info("RESYNC book from first snapshot (%s bid %s ask %s)",
                                 msg.symbol, self.market.best_bid(msg.symbol),
                                 self.market.best_ask(msg.symbol))
            elif isinstance(msg, TradeExecution):
                self.market.update_trade(msg)
                self._on_trade(msg)
            elif isinstance(msg, PortfolioUpdate):
                self.portfolio.apply_server_update(msg)
                self._on_portfolio(msg)
            elif isinstance(msg, SessionEvent):
                await self._on_session_event(msg)
            elif isinstance(msg, OrderAck):
                self._owner._unanswered = [
                    (tick, symbols) for tick, symbols in self._owner._unanswered
                    if msg.symbol not in symbols
                ]
                _, seq = self._answered(msg.symbol)
                self._owner.on_ack(msg.symbol, seq)
                self._owner.risk.on_answer()
                logging.info("ACK %s %s %d %s @ %.2f (%.0f ms)", msg.order_id[:8],
                             msg.side, msg.quantity, msg.symbol, msg.price,
                             (self._ack_lat[-1] if self._ack_lat else 0) * 1e3)
            elif isinstance(msg, ErrorMsg):
                if msg.code == "STP_CANCEL":   # about a resting order, not an answer to a send
                    logging.warning("STP_CANCEL %s", msg.message)
                    continue
                sym, _ = self._answered(None)  # the oldest unanswered order is the one rejected
                self.rejects += 1
                logging.warning("REJECT #%d [%s] %s (order on %s)", self.rejects, msg.code,
                                msg.message, sym or "?")
                self._owner.on_reject(msg.code, sym)
                self._owner.risk.on_reject(msg.code, sym)       # ⑪ reject storm → kill switch
            elif isinstance(msg, Leaderboard):
                self._on_leaderboard(msg)

    def _on_trade(self, msg: TradeExecution) -> None:
        """A trade printed. If it is ours: books first (authoritative), then patch
        the SDK portfolio at once.

        The exchange's PortfolioUpdate lags by a few ticks; without the patch the
        next sell would be sized on a stale position and could turn into a short.
        """
        me = _config.TEAM_ID
        if DESK_ID in (msg.buyer_id, msg.seller_id):            # ⑫ the house desk's prints
            self._owner.on_desk_print(msg.symbol, 1 if msg.buyer_id == DESK_ID else -1, int(msg.quantity))
        if me not in (msg.buyer_id, msg.seller_id):
            return                               # someone else's trade
        side = "buy" if msg.buyer_id == me else "sell"
        # The stock _on_trade only logs (with fee / 2, which is wrong: fee is the
        # full taker fee) and calls on_fill — so call on_fill directly instead
        fee = msg.fee if msg.taker_id == me else (-msg.maker_rebate if msg.maker_id == me else 0.0)
        self._owner.on_fill(side, msg.symbol, msg.quantity, msg.price, fee)
        self.ledger.apply_fill(side, msg.symbol, msg.quantity, msg.price, fee)
        d = msg.quantity if side == "buy" else -msg.quantity
        self.portfolio.positions[msg.symbol] = self.portfolio.positions.get(msg.symbol, 0) + d
        self.portfolio.cash -= d * msg.price + fee
        refs = self._owner._refs
        logging.info("FILL %s %d %s @ %.2f (fee %.2f) → %s · %s", side, msg.quantity, msg.symbol,
                     msg.price, fee, self.ledger.position_line(msg.symbol, refs),
                     self.ledger.summary(refs))

    def _book_ipo_allocations(self) -> None:
        """Use the announced offer price, even while other symbols have orders in flight."""
        for sym, offer in list(self._ipo_prices.items()):
            if sym not in self._ipo_pending:
                continue
            qty = (self.portfolio.positions.get(sym, 0)
                   - self.ledger.positions.get(sym, 0))
            if qty <= 0:
                continue
            self.ledger.apply_allocation(sym, qty, offer)
            self._ipo_pending.discard(sym)
            self._ipo_prices.pop(sym, None)
            self._entry_from_board.discard(sym)
            logging.info("IPO ALLOCATED %d %s @ %.2f", qty, sym, offer)

    def _on_portfolio(self, msg: PortfolioUpdate) -> None:
        """Recover state, book confirmed IPO allocations and starting grants."""
        state = self._update_state(msg)
        if self._resync:
            self._sync("PortfolioUpdate", state)
            return
        self._book_ipo_allocations()
        moved = {
            sym: msg.positions.get(sym, 0) - self.ledger.positions.get(sym, 0)
            for sym in set(msg.positions) | set(self.ledger.positions)
        }
        moved = {sym: qty for sym, qty in moved.items() if qty}
        if (moved and not self._owner._inflight and not self._session_open
                and not (set(moved) & self._ipo_pending)
                and all(qty > 0 for qty in moved.values())):
            for sym, qty in sorted(moved.items()):
                self.ledger.apply_grant(sym, qty, self._owner._refs.get(sym, 0.0))
                self._entry_from_board.add(sym)
            logging.info("GRANT starting shares: %s", moved)
        if self._closing:
            logging.info("Close reconciliation awaits a leaderboard with entry prices")

    def _on_leaderboard(self, msg: Leaderboard) -> None:
        """Keep our own leaderboard row: cash, positions, avg_cost, realized P&L, fees.

        The exchange sends no PortfolioUpdate when an existing seat reconnects
        (only on fills, dividends, IPO allocations…), but it broadcasts the
        leaderboard every tick, and our row is exactly what the dashboard shows.
        Also logs one TICK line per broadcast (replaces the stock rich print,
        whose rank was always "#?": the rows carry no rank, the list order is it).
        """
        self._owner._venue_tick = msg.tick
        for board in (msg.traders, msg.brokers):     # each list is sorted by net worth
            rank = next((i for i, e in enumerate(board, 1)
                         if e.get("team_id") == _config.TEAM_ID), None)
            if rank is not None:
                row = board[rank - 1]
                break
        else:
            return
        self._last_row = row
        self.portfolio.apply_server_update(PortfolioUpdate(
            team_id=_config.TEAM_ID,
            cash=float(row["cash"]),
            positions=dict(row["positions"]),
            realized_pnl=float(row.get("realized_pnl", 0.0)),
            unrealized_pnl=float(row.get("unrealized_pnl", 0.0)),
            total_fees_paid=float(row.get("total_fees_paid", 0.0)),
            total_rebates_earned=float(row.get("total_rebates_earned", 0.0)),
            net_worth=float(row.get("net_worth", self.portfolio._net_worth)),
            **{
                name: row[name]
                for name in (
                    "total_carry_paid", "liquidated", "gross_exposure",
                    "leverage", "margin_ratio", "borrowed", "max_leverage"
                )
                if name in row
            },
        ))
        logging.info("TICK %d · rank %d/%d · net_worth %s · realized %s · unrealized %s",
                     msg.tick, rank, len(board), f"{row.get('net_worth', 0.0):,.2f}",
                     f"{row.get('realized_pnl', 0.0):+,.2f}", f"{row.get('unrealized_pnl', 0.0):+,.2f}")
        state = self._row_state(row)
        if self._resync:
            self._sync("leaderboard", state)
            return
        self._book_ipo_allocations()
        # Grants / IPO allocations: the exchange's own book cost replaces our mark
        for sym in list(self._entry_from_board):
            if (
                not self.ledger.positions.get(sym)
                and not state["positions"].get(sym)
            ):
                self._entry_from_board.discard(sym)

            elif (
                state["avg_cost"].get(sym) is not None
                and self.ledger.positions.get(sym)
                == state["positions"].get(sym)
            ):
                self.ledger.avg_entry[sym] = state["avg_cost"][sym]
                self._entry_from_board.discard(sym)
        # The venue does not publish each interest/carry cash flow. Retain
        # bounded snapshot residuals, explicitly labelled as inferred adjustments.
        gap = state["cash"] - self.ledger.cash
        limit = max(ACCRUAL_MAX_ABS, ACCRUAL_MAX_FRAC * abs(self.ledger.cash))
        if gap and not self._owner._inflight and abs(gap) <= limit:
            self._inferred_cash_adjustments += gap
            logging.info(
                "INFERRED_CASH_ADJUSTMENT delta=%+.4f cumulative_this_run=%+.4f "
                "source=snapshot_residual (not independently verified interest)",
                gap, self._inferred_cash_adjustments,
            )
            self.ledger.accrue(gap)
        if self._closing:
            self._reconcile_close("leaderboard", state)

    @staticmethod
    def _row_state(row: dict) -> dict:
        """The exchange's books from a leaderboard row (the dashboard's numbers)."""
        return {"cash": float(row.get("cash", 0.0)),
                "positions": dict(row.get("positions") or {}),
                "realized_pnl": float(row.get("realized_pnl", 0.0)),
                "avg_cost": dict(row.get("avg_cost") or {}),
                "fees": float(row.get("total_fees_paid", 0.0))
                        - float(row.get("total_rebates_earned", 0.0))}

    @staticmethod
    def _update_state(msg: PortfolioUpdate) -> dict:
        """The exchange's books from a PortfolioUpdate (no entry prices in it)."""
        return {"cash": msg.cash, "positions": dict(msg.positions),
                "realized_pnl": msg.realized_pnl,
                "fees": msg.total_fees_paid - msg.total_rebates_earned}

    def _sync(self, source: str, state: dict) -> None:
        """Adopt the exchange's books after a (re)connect and log what differed."""
        diffs = self.ledger.sync_from(marks=self._owner._refs, **state)

        entries = state.get("avg_cost") or {}
        self._entry_from_board.update(
            set(self.ledger.positions) - set(entries)
        )
        self._entry_from_board.difference_update(entries)

        self._resync = False
        if diffs:
            logging.info("RESYNC from %s — adopted %d difference(s):\n%s", source, len(diffs),
                         "\n".join(f"    {d}" for d in diffs))
        else:
            logging.info("RESYNC from %s — books already agree", source)
        self._log_books()

    def _reconcile_close(self, source: str, state: dict) -> None:
        """Check accounting and P&L at the leaderboard's valuation marks."""
        row = self._last_row or {}
        logging.info(
            "CASH_AUDIT inferred_adjustments_this_run=%+.4f "
            "recorded_nontrade_flows=%+.4f residual_after_adjustments=%+.4f",
            self._inferred_cash_adjustments, self.ledger.accruals,
            state["cash"] - self.ledger.cash,
        )
        diffs = self.ledger.reconcile(**state)

        marks = {}
        missing = set()
        by_symbol = row.get("unrealized_by_sym") or {}

        for sym, qty in state["positions"].items():
            if not qty:
                continue

            if (
                sym not in state.get("avg_cost", {})
                or sym not in by_symbol
            ):
                missing.add(sym)
                continue

            # Recover the venue's mark from its per-symbol valuation:
            # unrealized = (mark - average_cost) * quantity.
            marks[sym] = (
                state["avg_cost"][sym]
                + float(by_symbol[sym]) / qty
            )

        missing.update(set(self.ledger.positions) - set(marks))
        expected = row.get("unrealized_pnl")

        if expected is None:
            missing.add("unrealized_pnl")

        if missing:
            logging.warning(
                "RECONCILE at close — INCOMPLETE valuation data: %s; "
                "accounting differences: %s",
                sorted(missing), diffs,
            )
            self.ledger.save(self._state_path)
            return

        self._closing = False
        actual = self.ledger.unrealized_pnl(marks)

        if abs(actual - float(expected)) > 1.0:
            diffs.append(
                f"unrealized: ours {actual:+.2f} "
                f"vs exchange {expected:+.2f}"
            )

        if diffs:
            logging.warning(
                "RECONCILE at close vs %s — MISMATCH: %s",
                source, diffs,
            )
        else:
            logging.info(
                "RECONCILE at close vs %s — OK: accounting and "
                "unrealized P&L match at venue valuation marks "
                "(ours %+.2f, exchange %+.2f)",
                source, actual, expected,
            )

        self.ledger.save(self._state_path)

    def _check(self) -> str:
        """Our books vs the latest leaderboard row, for the BOOKS header."""
        if self._resync:
            return "waiting for the first exchange snapshot"
        if self._last_row is None:
            return "no leaderboard row yet"
        nw = f"net_worth {self._last_row.get('net_worth', 0.0):,.2f}"
        if self._owner._inflight:
            return f"{nw} · check skipped (order in flight)"
        diffs = self.ledger.reconcile(**self._row_state(self._last_row))
        return f"{nw} · " + ("accounting fields match (cash includes disclosed adjustments)" if not diffs else "MISMATCH: " + "; ".join(diffs))

    def _log_books(self, title: str = "BOOKS") -> None:
        """The books as an aligned table, headed by the exchange check."""
        logging.info("%s · %s\n%s", title, self._check(), self.ledger.table(self._owner._refs))

    async def _housekeeping(self) -> None:
        """Every second: periodic books line, state save, optional induced drop."""
        last = time.monotonic()
        while True:
            await asyncio.sleep(1.0)
            now = time.monotonic()
            if now - last >= STATUS_EVERY_S:
                last = now
                if self._resync:
                    logging.info("BOOKS · %s", self._check())
                else:
                    self.ledger.seed_missing_entries(self._owner._refs)
                    self._log_books()
                    self.ledger.save(self._state_path)
                logging.info("LAT %s", self.latency_line())
            self._save_session()
            self._risk_tick(now)
            if DROP_AFTER_S and not self._dropped and now - self._t0 >= DROP_AFTER_S:
                self._dropped = True
                logging.warning("INDUCED DROP after %.0fs — closing the socket", DROP_AFTER_S)
                await self._ws.close()

    def _risk_tick(self, mono: float) -> None:
        """⑪ Once a second: stops, automatic kill triggers, the human control file."""
        risk = self._owner.risk
        marks = dict(self._owner._mids)
        marks.update({k: v for k, v in self._owner._refs.items() if v})
        nw = _nw(self.portfolio, self.market) if self._session_open and not self._resync else None
        for what in risk.evaluate(marks, nw):
            logging.warning("RISK %s", what)
        if mono - self._risk_status_t >= STATUS_EVERY_S:
            self._risk_status_t = mono
            logging.info("RISK %s", risk.status_line(marks))
            risk.save()
        elif risk.events and risk.events[-1][0] >= risk.now() - 1.5:
            risk.save()                  # something just fired: persist the latch now

    # ── Orders and session events ─────────────────────────────────────────

    async def _place_order(self, signal: Signal) -> None:
        """Apply final position guards, then send a typed IOC order."""
        if (
            self.auction
            or not self._session_open
            or self._resync
            or self._first_book
            or self.entry_pending(signal.symbol)
        ):
            return

        if signal.symbol in self._owner._inflight:
            return

        # ⑦ Last gate before the wire: halted symbol → no order, no reject.
        if self._owner._market_halt or signal.symbol in self._owner._halted:
            return

        pos = self.portfolio.positions.get(signal.symbol, 0)

        if signal.side == "buy":
            qty = min(
                signal.quantity,
                max(0, SEAT_POSITION_CAP - pos),
                max(0, VENUE_POSITION_LIMIT - pos),   # ⑦ the scenario's own limit, enforced here too
            )
        elif W6_RIDE and SHORTS_ALLOWED and not self._owner.is_ssr(signal.symbol):
            # ⑧ Shorts allowed: never below −SEAT_POSITION_CAP (nor the venue limit).
            qty = min(signal.quantity,
                      max(0, pos + SEAT_POSITION_CAP),
                      max(0, pos + VENUE_POSITION_LIMIT))
        else:
            # Long-only (or SSR): sell existing long inventory only.
            qty = min(signal.quantity, max(0, pos))

        if qty <= 0:
            return

        # ⑪ Last pre-trade check, with every order still in flight counted as held
        if qty != signal.quantity:
            signal = signal.model_copy(update={"quantity": qty})
        qty = self._owner.risk_check(signal, self.market, self.portfolio).qty
        if qty <= 0:
            return

        # ⑨ Client-side rate limit: stay under the venue's per-tick quota instead of
        # finding it with a RATE_LIMITED reject (Nov 6 live: reject #2).
        mono = time.monotonic()
        self._tokens = min(ORDER_BUCKET_CAP, self._tokens + (mono - self._tok_t) * ORDER_BUCKET_RATE)
        self._tok_t = mono
        if self._tokens < 1.0:
            self.throttled += 1
            return                                  # next loop pass will retry
        self._tokens -= 1.0
        self.sent += 1

        signal = signal.model_copy(update={"quantity": qty})
        self._owner.on_sent(signal)
        self._unacked.append((signal.symbol, self._owner._seq, mono))

        logging.info(
            "Order sent: %s %d %s @ %.2f (IOC)",
            signal.side, qty, signal.symbol, signal.price,
        )

        await self._send(PlaceOrder(
            team_id=_config.TEAM_ID,
            symbol=signal.symbol,
            side=signal.side,
            order_type="ioc",
            price=signal.price,
            quantity=qty,
        ))

    async def trading_loop(self) -> None:
        """⑧ Every TICK_INTERVAL: all orders the strategy wants this pass, not just one."""
        while True:
            await asyncio.sleep(_config.TICK_INTERVAL_SEC)
            if not self._session_open:
                continue
            await self._flush_signals()

    async def _flush_signals(self) -> None:
        self._owner.risk.poll_control()        # ⑪ a human command acts within one loop pass
        try:
            sigs = self._owner.signals(self.market, self.portfolio)
        except Exception:
            logging.exception("Strategy raised an exception — skipping pass")
            self._owner.risk.on_error()                          # ⑪ error storm → kill switch
            return
        for sig in sigs:
            await self._place_order(sig)
        if sigs and self._event_t is not None:
            logging.info("LAT event→send %.1f ms (%d orders)",
                         (time.monotonic() - self._event_t) * 1e3, len(sigs))
            self._event_t = None
        self._save_session()

    async def _on_session_event(self, msg) -> None:
        """Auction gate, IPO/dividend bookkeeping, close-of-session reconcile."""
        await self._on_session_event_inner(msg)
        # ⑧ Fast path: the touch is swept within 1–2 ticks of the news — send now,
        # do not wait for the next loop pass.
        if (W6_RIDE and msg.event in ("CALENDAR_EVENT", "SHOCK", "FLASH", "NEWS") and self._session_open
                and not self.auction):
            await self._flush_signals()

    async def _on_session_event_inner(self, msg) -> None:
        d = msg.data or {}
        if msg.event in ("CALENDAR_EVENT", "SHOCK", "FLASH"):
            self._event_t = time.monotonic()
        if msg.event == "SESSION_OPEN":
            cfg = ((d.get("scenario") or {}).get("config") or {})
            if cfg.get("SSR_TRIGGER_PCT"):
                self._owner._ssr_pct = float(cfg["SSR_TRIGGER_PCT"])
            if not d.get("late_join"):
                self._owner.on_real_open()       # ⑨ new day: SSR cleared, baselines re-set
                self._owner.risk.start_session(_nw(self.portfolio, self.market), force=True)
                self._opens_until = time.monotonic() + 10.0
                logging.info("SESSION_OPEN (real): SSR cleared, capturing open marks")
        if msg.event in AUCTION_EVENTS:
            self.auction = True
        elif msg.event in ("SESSION_OPEN", "SESSION_CLOSED"):
            self.auction = False
        if msg.event == "IPO_OPEN" and d.get("symbol"):
            self._ipo_pending.add(d["symbol"])
        elif msg.event == "IPO_PRICED":
            sym, offer = d.get("symbol"), d.get("offer_price")
            if sym and offer is not None and float(offer) > 0:
                self._ipo_prices[sym] = float(offer)
                self._ipo_pending.add(sym)
                self._book_ipo_allocations()
        elif msg.event == "IPO_LISTED":
            self._ipo_pending.discard(d.get("symbol", ""))
        elif msg.event == "DIVIDEND" and d.get("symbol"):
            self.ledger.apply_dividend(d["symbol"], float(d.get("amount_per_share", 0)))
        elif msg.event == "SESSION_CLOSED":
            # Reconcile on the next exchange snapshot after the close (the books are final by then)
            self._closing = True
            self._log_books("BOOKS at close")
            logging.info("SESSION SUMMARY connects=%d rejects=%d", self._connects, self.rejects)
        await super()._on_session_event(msg)

    async def flatten_all_positions(self) -> None:
        """Disabled. The stock version sends market orders after the close, and an
        order after the close is always rejected (the 10 rejects per seat in the
        week-2 recording were exactly this)."""


if __name__ == "__main__":
    MyTrader().run()
