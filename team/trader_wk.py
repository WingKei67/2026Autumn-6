"""
team/trader_wk.py — Trader 1 (seat 6_rings_trader_1), the season strategy. Owner: Yao Zhao (GitHub WingKei67).

Provenance (2026-12-11 port, logic unchanged): byte-for-byte team/trader.py at commit ee28a88
(tag trader1-production-week7-20261113, "Unchanged production rollback"), with only its own imports renamed
to the *_wk copies (team.ledger -> team.ledger_wk, team.risk -> team.risk_wk, team.event2 -> team.event2_wk,
team.inventory_risk -> team.inventory_risk_wk) so it no longer collides with Yiran Shao's team/risk.py and
team/ledger.py on develop. Attribution: the Phase 1 survivable base (own books, reconnect, typed wire, ORCA IPO;
75ee1ce) and the parent ShockSwitchTrader in week2/week02_alpha_bot.py are Jiacheng Li's; everything listed as
① – ⑥ below beyond that base, plus event2, inventory_risk and the Trader 1 research, is Yao Zhao's (16 commits,
Oct 24 – Nov 13). In weeks 7 – 8 production ran this module inside the per-venue NG150 workers
(team/week7*.py, team/ng150r*.py), which are NOT ported; the Dec 6 finale ran team/trader_finale_wk.py instead.

Run on develop:  make trader BOT=6_rings_trader_1 TRADER_MODULE=team.trader_wk
6 Rings — trader bot.

The week-2 ShockSwitchTrader plus SHOCK handling, a reaction guarantee,
a reject-free order flow, an IPO indication, its own books and a
reconnect loop that survives a full session.

Notes:
- The parent ShockSwitchTrader (week2/week02_alpha_bot.py) does nothing in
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
         - at most one order in flight per seat, retained until IOC completion
         - update local position and cash on the fill itself, without waiting
           for the PortfolioUpdate that arrives a few ticks later
         - per-seat position cap SEAT_POSITION_CAP (the team's 800-share
           limit is split across the seats)
         - no orders during the auctions or after the close
    ④ IPO indication: bid the top of the range, for as many shares as this
       seat can still hold under its cap, and no more than cash allows
    ⑤ Books (team/ledger_wk.py): position, average entry, realized/unrealized
       P&L and fees per symbol, built from fills only, resynced from the
       exchange on every (re)connect and reconciled against it at the close
    ⑥ Survival: reconnect with exponential backoff + jitter, rebuild state
       from the first snapshot after a reconnect, log every handshake, ack,
       reject and fill to logs/<seat>_<time>.log

Run one seat (the seats' SEAT_POSITION_CAP must sum to at most the team limit):
    TEAM_ID=6_rings_trader_2 TICK_INTERVAL=0.1 SEAT_POSITION_CAP=150 python -m team.trader_wk

Record reconnect evidence (drop the socket once, 300 s after start):
    DROP_AFTER_S=300 TEAM_ID=6_rings_trader_2 python -m team.trader_wk

Backtest on a recorded class session:
    python week2/week02_event_backtest.py sessions/<tape>.jsonl \\
        --module team/trader_wk.py --bot MyTrader --tick 0.1
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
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
                             CancelOrder, PlaceOrder, PortfolioUpdate, SessionEvent, TradeExecution)
from team.ledger_wk import Ledger
from team.event2_wk import Event2Config, Event2Engine, NON_SHARE_SYMBOLS
from team.risk_wk import log_state, acquire_seat_lock
from week2.week02_alpha_bot import ShockSwitchTrader, MAX_CHUNK, RIDE_TAKE, FADE_STOP, _depth


import week2.week02_alpha_bot as _parent
for _k, _cast in (("RISK_FRACTION", float), ("MAX_SHARES", int), ("KILL_SWITCH", float),
                  ("VENUE_POSITION_CAP", int), ("EDGE_OVER_COST", float)):
    if os.environ.get("TRADER_" + _k):
        setattr(_parent, _k, _cast(os.environ["TRADER_" + _k]))


def _depth_bids(market, sym, limit):
    return _depth(market, sym, "bids", limit)
from team.inventory_risk_wk import ENDOWMENT, INITIAL, InventoryRisk, LEGACY, RiskConfig, RESTORED, STRATEGY

# ① A SHOCK carries no ramp shape (ramp_ticks / overshoot): reuse the last CALENDAR_EVENT's
DEFAULT_RAMP_TICKS = 15       # before any CALENDAR_EVENT has been seen (exchange default)
DEFAULT_OVERSHOOT = 1.3
MAX_SHOCK_PCT = 0.20          # a derived move above 20% means our price is stale → don't trade

# ② Reaction guarantee
REACT_AFTER_TICKS = 20        # fallback after 20 venue ticks; grading window is 60
REACT_BID_DISCOUNT = 0.02     # that order: a 1-share IOC bid 2% under the best bid (won't fill, just "reacts")

# ③ No rejects
# TRADER_SEAT_CAP_MAX (research, default 150) lifts the team's 150-share seat split; the EXCHANGE still enforces the
# team-wide limit (±1,000 in weeks 6-10, all team seats summed).
SEAT_POSITION_CAP = min(int(os.environ.get("TRADER_SEAT_CAP_MAX", "150")),
                        max(1, int(os.environ.get("SEAT_POSITION_CAP", "150"))))
# Phase 2 safety: this trader's long notional cannot consume more than 40% of
# its registered $175k starting equity. The exchange liquidates below 50%.
TRADER_STARTING_EQUITY = 175_000.0
TRADER_GROSS_CAP = float(os.environ.get("TRADER_GROSS_CAP", "70000"))
TRADER_CASH_RESERVE = float(os.environ.get("TRADER_CASH_RESERVE", "0.60"))   # fraction of starting equity never spent on buys (deployed value)
# Inventory-aware gross room (research/TRADER1_PROFIT.md; default OFF = unchanged). The 70k cap was sized for
# ~58k of granted shares, i.e. ~12k of room for event entries. Accumulated grants pushed live inventory to
# ~76k, so the flat cap silently blocks every entry. With TRADER_ACTIVE_ROOM > 0 the cap becomes
# max(TRADER_GROSS_CAP, initial-inventory value now + TRADER_ACTIVE_ROOM): never tighter than today, and active
# room never larger than the original design. Initial inventory = ENDOWMENT/IPO/LEGACY lots (provenance).
TRADER_ACTIVE_ROOM = float(os.environ.get("TRADER_ACTIVE_ROOM", "0"))
# Unconditional core restore after a FADE (buy back derisked inventory at ask*1.003 whatever the price).
# TRADER_RESTORE_CORE=0 skips only that leg; trough re-entries in the FADE "enter" state are unchanged.
TRADER_RESTORE_CORE = os.environ.get("TRADER_RESTORE_CORE", "1").strip().lower() not in ("0", "false", "no")
# Round II execution study (research/TRADER1_EXECUTION_STUDY.md; default "ioc" = unchanged C3 behaviour).
#   maker_entry    B: FADE/RIDE entries rest passively (bounded wait, re-posted, no taker fallback)
#   maker_adaptive C: non-urgent legs (FADE trough entries/buy-backs, target/time exits) rest, then IOC remainder
#   maker_hybrid   D: C + low-conviction (|pct| < MAKER_HIGH_CONVICTION) RIDE entries rest; high-conviction stay IOC
# Protective exits, derisk sells and stop exits are ALWAYS IOC; any of them pre-empts a resting order at once.
TRADER_EXECUTION = os.environ.get("TRADER_EXECUTION", "ioc").strip().lower()
EXECUTION_MODES = ("ioc", "maker_entry", "maker_adaptive", "maker_hybrid")
MAKER_WAIT_S = 3.0             # a resting order lives at most ~3 venue ticks (event ramps are ~15 ticks)
MAKER_FALLBACK_S = 15.0        # after a maker attempt on (symbol, side), C/D send the remainder as IOC
MAKER_HIGH_CONVICTION = 0.04   # |announced pct| at or above which D keeps RIDE entries urgent
# Round II sizing: TRADER_CONVICTION_ROOM=1 scales the active room by the plan's announced |pct|
# (<2 %: 0.5x, 2-4 %: 1x, 4-6 %: 1.5x, >=6 %: 2x). Default 0 = flat room (C3).
TRADER_CONVICTION_ROOM = os.environ.get("TRADER_CONVICTION_ROOM", "0").strip().lower() in ("1", "true", "yes")
# Short-selling / inventory study (research/TRADER1_SHORTS_STUDY.md). Both default OFF (= C3).
# TRADER_EVENT_SHORTS=1: after an announced NEGATIVE event whose designed short edge clears SHORT_EDGE_MULT x the
#   round-trip taker cost, short (only once the seat holds no inventory in the symbol) during the first half of the
#   ramp, never below half the announced move; cover at the announced trough, at ramp end, on a squeeze stop, or at
#   once if the short has no live plan (restart, week change). Same gross cap / active room as buys.
# TRADER_LEGACY_OVERSHOOT=1: after a large POSITIVE event, sell initial (legacy/endowed/IPO) inventory into the
#   announced overshoot (same take level as the RIDE exit), never buying it back.
# Aggressive-research knobs (all default = C3/S1 behaviour).
TRADER_SHORT_ROOM = float(os.environ.get("TRADER_SHORT_ROOM", "0"))       # >0: per-event short notional (else active room)
TRADER_CONVICTION_MULTS = tuple(float(x) for x in os.environ.get("TRADER_CONVICTION_MULTS", "0.5,1,1.5,2").split(","))
# Volatility-adjusted sizing: room x clip(median sigma across symbols / sigma(symbol), 0.5, 2) (fixed-dollar if 0).
TRADER_VOL_SIZING = os.environ.get("TRADER_VOL_SIZING", "0").strip().lower() in ("1", "true", "yes")
TRADER_LIQUIDATE_LEGACY = os.environ.get("TRADER_LIQUIDATE_LEGACY", "0").strip().lower() in ("1", "true", "yes")
TRADER_EVENT_SHORTS = os.environ.get("TRADER_EVENT_SHORTS", "0").strip().lower() in ("1", "true", "yes")
TRADER_LEGACY_OVERSHOOT = os.environ.get("TRADER_LEGACY_OVERSHOOT", "0").strip().lower() in ("1", "true", "yes")
SHORT_EDGE_MULT = float(os.environ.get("TRADER_SHORT_EDGE_MULT", "2.0"))      # designed edge (ov - 0.5)|pct| must be >= 2 x (2 x taker)  → |pct| >= ~2 % at 40 bps
SHORT_ENTRY_FRAC = 0.5     # never short below pre * (1 + 0.5 pct): the first half of the move only
SHORT_SQUEEZE = 0.5        # cover if mid >= entry * (1 + 0.5 |pct|)
TRIM_EDGE_MULT = 2.0       # (RIDE_TAKE*ov - 1) pct must be >= 2 x taker → pct >= ~4.7 % at 40 bps, ov 1.3
# Venue velocity halt: 5 % move in 60 s halts the symbol for ~300 s (announced in TRADING_HALT messages). A short
# whose scripted move ov*|pct| reaches it is trapped through the halt and can be trapped through the session close
# (dev5: 17/240 runs ended short). Event shorts are therefore limited to scripted moves below 4.5 %.
SHORT_MAX_SCRIPTED_MOVE = float(os.environ.get("TRADER_SHORT_MAX_MOVE", "0.045"))
TRADER_EQUITY_HALT = 0.70 * TRADER_STARTING_EQUITY
BUY_FEE_BUFFER = 0.005  # worst-case local allowance beyond published taker fee
AUCTION_EVENTS = ("SESSION_PREOPEN", "SESSION_PRECLOSE")   # auctions accept limit orders only; we stay out

# ④ IPO
IPO_CASH_BUFFER = 0.95        # subscribe with at most 95% of cash: an indication above cash is a reject

# ⑤⑥ Books and survival
BACKOFF_MIN_S, BACKOFF_MAX_S = 1.0, 30.0   # reconnect waits 1 s, 2 s, 4 s … up to 30 s, times a random jitter
STABLE_S = 30.0                             # a connection that lived 30 s was healthy: restart the backoff at 1 s
STATUS_EVERY_S = 30.0                       # log the books every 30 s
INFLIGHT_STALL_S = 20.0                     # no terminal confirmation this long → fail-closed reconnect + resync
ACCRUAL_MAX_ABS, ACCRUAL_MAX_FRAC = 5.0, 1e-4   # largest cash gap per leaderboard row taken as interest/carry
DROP_AFTER_S = float(os.environ.get("DROP_AFTER_S", "0"))   # > 0: close the socket once after N s (reconnect evidence)
STATE_DIR = pathlib.Path(__file__).resolve().parent / "state"
LOG_DIR = pathlib.Path(__file__).resolve().parent.parent / "logs"

# The wire: every exchange → bot frame is one model of this discriminated union on `type`
WIRE: TypeAdapter[AnyExchangeMessage] = TypeAdapter(AnyExchangeMessage)


# Graded season weeks in which this seat may trade (week 5 was the first graded week;
# weeks 6-10 unlock shorts, post-only, multi-venue, futures ...). Open play (week 0-4) stays disabled.
GRADED_WEEKS = range(5, 11)


class MyTrader(ShockSwitchTrader):
    """ShockSwitchTrader + SHOCK handling + reaction guarantee + reject-free orders + IPO.
    The strategy itself is the parent's event strategy plus the additions above."""

    def __init__(self, strategy: str | None = None, event2_config: Event2Config | None = None,
                 risk_config: RiskConfig | None = None, restore_core: bool | None = None,
                 active_room: float | None = None, execution: str | None = None,
                 conviction_room: bool | None = None, event_shorts: bool | None = None,
                 legacy_trim: bool | None = None) -> None:
        super().__init__()
        self.event_shorts = TRADER_EVENT_SHORTS if event_shorts is None else bool(event_shorts)
        self.legacy_trim = TRADER_LEGACY_OVERSHOOT if legacy_trim is None else bool(legacy_trim)
        self.shorts: dict[str, dict] = {}       # symbol -> event short plan
        self.trims: dict[str, dict] = {}        # symbol -> legacy overshoot trim plan
        self.execution = (execution or TRADER_EXECUTION).lower()
        if self.execution not in EXECUTION_MODES:
            raise ValueError(f"unknown TRADER_EXECUTION {self.execution!r}")
        self.conviction_room = TRADER_CONVICTION_ROOM if conviction_room is None else bool(conviction_room)
        self._maker: dict[str, dict] = {}          # symbol -> live resting (maker) order state
        self._maker_tried: dict[tuple, float] = {} # (symbol, side) -> when a maker attempt ended
        self._last_mkt = None
        self.restore_core = TRADER_RESTORE_CORE if restore_core is None else bool(restore_core)
        self.active_room = TRADER_ACTIVE_ROOM if active_room is None else max(0.0, float(active_room))
        self.risk_config = risk_config or RiskConfig.from_env()
        self.risk: InventoryRisk = InventoryRisk(self.risk_config, None, clock=lambda: self.now())
        self._purpose: dict[str, str] = {}      # symbol -> purpose of the signal just generated
        self._order_purpose: dict[str, str] = {}  # symbol -> purpose of the order in flight
        self._week = 0
        # Short-sale gate state (public: scenario flags, SSR_ON / MARKET_STATE). Fails closed.
        self._shorts_allowed = False
        self._scenario_short_permission = False
        self._short_gate_known = False
        self._ssr: set[str] = set()
        self._last_market = None
        self.strategy = (strategy or os.environ.get("TRADER_STRATEGY", "baseline")).lower()
        if self.strategy not in ("baseline", "event2"):
            raise ValueError(f"unknown TRADER_STRATEGY {self.strategy!r}")
        self.event2 = (Event2Engine(self, event2_config or Event2Config.from_env())
                       if self.strategy == "event2" else None)
        self._venue_tick = 0
        self.ramp_ticks = DEFAULT_RAMP_TICKS
        self.overshoot = DEFAULT_OVERSHOOT
        self._unanswered: list[tuple[int, set[str]]] = []   # events not yet answered: (venue_tick, symbols)
        self._inflight: dict[str, list] = {}                  # orders in flight: symbol → [side, unfilled qty, sent at]
        self._stop_note: dict[str, str] = {}     # last logged reason a pending exit could not be sent
        self._refs: dict[str, float] = {}                     # symbol → the exchange's fair price ref_price (for SHOCK)
        self._portfolio = None                                # set by _Bot: on_ipo gets no portfolio argument
        self._halted_symbols: set[str] = set()
        self._halt_until = {}
        self._market_halted = False
        self._week5_active = False  # avoid consuming risk in open play
        self._resume_pending: set[str] = set()
        self._resume_sent: set[str] = set()  # ACKs must correspond to POST-resume orders
        self._resume_retry_after: float = 0.0  # avoid rapid-fire rejected probes after reconnect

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
        # Primary-market allocations bypass normal order risk checks. Week 5
        # has no IPO event; keep this unrelated exposure path closed.
        if self._week == 5:
            return None
        pf = self._portfolio
        pos = int(pf.positions.get(symbol, 0)) if pf else 0
        qty = min(SEAT_POSITION_CAP - max(pos, 0), shares)    # room left under the cap, at most the deal size
        if pf and hi > 0:
            qty = min(qty, int(pf.cash * IPO_CASH_BUFFER // hi))   # shares our cash can pay for
        if qty <= 0:
            logging.info("IPO %s: no room under the %d-share seat cap — passing",
                         symbol, SEAT_POSITION_CAP)
            return None
        logging.info("IPO %s: indicating %d up to $%.2f (range $%.2f–%.2f, %d offered)",
                     symbol, qty, hi, lo, hi, shares)
        return qty, hi

    def on_event(self, event: str, message: str, data: dict) -> None:
        """Market news arrives here (CALENDAR_EVENT, SHOCK, DIVIDEND, IPO_* …).
        The parent only handles CALENDAR_EVENT; we do our part first."""
        # The live server switches from open play to Week 5 at 17:00:20.
        # Throw away any old Week-0 trading plans, but NOT real inventory.
        if event == "WEEK_CHANGED":
            self._set_week(data)
            if self.event2:
                self.event2.reset()
            self.plans.clear()
            self.shorts.clear()
            self.trims.clear()
            self._unanswered.clear()
            self._resume_pending.clear()
            self._resume_sent.clear()
            self._halted_symbols.clear()
            self._market_halted = False
            logging.info("RISK WEEK %02d — old plans cleared; graded=%s shorts=%s",
                         int(data.get("week", 0)), self._week5_active, self._shorts_allowed)
            return
        if event == "SSR_ON" and data.get("symbol"):
            self._ssr.add(data["symbol"])
        if event == "MARKET_STATE":
            # Reconnect recovery needs an explicit, complete snapshot for this
            # week. Missing SSR data is unknown, never an empty restriction set.
            ssr = data.get("ssr_active")
            halted = data.get("halted_symbols")
            current = (type(data.get("week")) is int and data["week"] == self._week)
            complete = (isinstance(ssr, list) and all(isinstance(x, str) for x in ssr)
                        and isinstance(halted, list) and all(isinstance(x, str) for x in halted)
                        and type(data.get("market_halted")) is bool)
            if current:
                self._set_week(data)  # honor any explicit permission/revocation in this snapshot
            if current and complete:
                self._ssr = set(ssr)
                self._short_gate_known = True
                self._shorts_allowed = self._scenario_short_permission
            elif isinstance(ssr, list):
                # Partial/stale messages may add restrictions, never remove them.
                self._ssr.update(x for x in ssr if isinstance(x, str))
        # Week 5: disable ALL new orders while a circuit breaker is active.
        if event == "TRADING_HALT":
            symbol = data.get("symbol")
            if symbol:
                self._halted_symbols.add(symbol)
                self._halt_until[symbol] = float(data.get("resume_at", float("inf")))
                self._resume_pending.discard(symbol)
                self._resume_sent.discard(symbol)
                logging.warning("RISK HALT %s — all orders paused", symbol)
            return
        if event == "TRADING_RESUMED":
            self._resume_retry_after = 0.0
            symbol = data.get("symbol")
            if symbol:
                self._halted_symbols.discard(symbol)
                self._resume_pending.add(symbol)
                self._resume_sent.discard(symbol)
                logging.info("RISK RESUMED %s — will submit a 1-share test order", symbol)
            return
        if event == "MARKET_HALT":
            self._market_halted = True
            logging.warning("RISK MARKET HALT — all orders paused")
            return
        if event == "MARKET_RESUMED":
            self._resume_retry_after = 0.0
            self._market_halted = False
            self._resume_pending.update(self._mids)
            self._resume_sent.clear()
            logging.info("RISK MARKET RESUMED — trading enabled")
            return
        if event == "LIQUIDATION":
            logging.info("LIQUIDATION notice team=%s ours=%s", data.get("team_id"),
                         data.get("team_id") == _config.TEAM_ID)
            # LIQUIDATION is broadcast to EVERY connected bot; do not stop
            # trading because someone else's account was liquidated.
            if data.get("team_id") == _config.TEAM_ID:
                logging.error("RISK CRITICAL: OUR account liquidated — stop entries")
                self._market_halted = True
            return
        # An event that names symbols → remember it for the ② reaction guarantee
        if data.get("tick") is not None:
            self._venue_tick = int(data["tick"])
        if event in ("CALENDAR_EVENT", "SHOCK") and data.get("affected"):
            # Cash-settled futures (ARENA10) are outside this seat's share-only ledger and risk
            # model: never plan, react to, or trade them (week 9/10 cash divergence defect).
            data = dict(data, affected=[x for x in data["affected"] if x not in NON_SHARE_SYMBOLS])
            # A stopped symbol is never re-entered this process: plan nothing for it, and do not
            # queue a 1-share reaction bid that the outbound gate would drop on every tick.
            data["affected"] = [x for x in data["affected"] if x not in self.risk.exits]
            self._unanswered.append((self._venue_tick, {x for x in data["affected"]
                                                        if x not in self.risk.exited_at}))
        # Remember the latest ramp shape; SHOCK needs it
        if event == "CALENDAR_EVENT":
            self.ramp_ticks = int(data.get("ramp_ticks") or self.ramp_ticks)
            self.overshoot = float(data.get("overshoot") or self.overshoot)
        if self.event2 is None and event in ("CALENDAR_EVENT", "SHOCK") and (self.event_shorts or self.legacy_trim):
            self._extension_plans(event, data)
        if self.event2 is not None:
            # Event2 owns event handling; the parent's RIDE/FADE plans are not created.
            if event == "CALENDAR_EVENT":
                self.event2.on_calendar(data, self._portfolio, self._last_market)
            elif event == "SHOCK":
                self.event2.on_shock(data, self._portfolio, self._last_market)
            return
        if event == "SHOCK":
            self._on_shock(data)   # we translate SHOCK ourselves; the parent never sees it
            return
        super().on_event(event, message, data)

    def _set_week(self, data: dict) -> None:
        """Week-aware activation + public short gate. Weeks outside GRADED_WEEKS stay disabled."""
        week = data.get("week", (data.get("scenario") or {}).get("week"))
        if week is None:
            return
        week = int(week)
        if week != self._week:
            self._scenario_short_permission = False  # no permission inherited from another week
        self._week = week
        self._week5_active = self._week in GRADED_WEEKS
        flags = (data.get("scenario") or data).get("flags", {}) or {}
        if "shorts_allowed" in flags:
            # Only explicit venue permission can enable shorts; omission is not revocation.
            self._scenario_short_permission = flags["shorts_allowed"] is True
        self._shorts_allowed = self._scenario_short_permission and self._short_gate_known

    def on_session_open(self, data: dict) -> None:
        """SESSION_OPEN is not dispatched to on_event by the adapter; the bot calls this."""
        if not data.get("late_join", False):
            # SSR_ON may precede SESSION_OPEN; only explicit state clears restrictions.
            self._short_gate_known = True
            self.risk.new_session()
        else:
            # A late join/reconnect cannot see SSR it missed: stay long-only until MARKET_STATE says otherwise.
            pass  # keep closed until a complete current-week MARKET_STATE confirms SSR/halts
        self._set_week(data)

    def _on_shock(self, data: dict) -> None:
        """Turn a SHOCK (target prices, no pct) into one CALENDAR_EVENT per symbol,
        so the parent's RIDE/FADE logic runs unchanged.

        The exchange walks the fair price to the target, so pct = target / fair − 1.
        The book mid can sit far from the fair price, so ref_price comes first
        and the mid is only a fallback.
        """
        targets = data.get("prices") or {}             # symbol → target price
        for sym in data.get("affected") or []:
            pre = self._refs.get(sym) or self._mids.get(sym)
            target = targets.get(sym)
            if not pre or not target or sym in self.plans:
                continue    # unseen symbol / no target / a plan already running → skip
            pct = float(target) / pre - 1.0
            if abs(pct) > MAX_SHOCK_PCT:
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
        self._last_mkt = market
        if self._market_halted:
            self._maker_cancel_all("market halt")
            return None
        risk_exit = self._protective_exit(market, portfolio)
        if risk_exit is not None:
            self._purpose[risk_exit.symbol] = "exit"
            return risk_exit
        if self.event_shorts or self.legacy_trim:
            cover = self._short_cover(market, portfolio)
            if cover is not None:
                self._purpose[cover.symbol] = "short_cover"
                return None if cover.symbol in self._inflight else cover
        now = self.now()
        # 1. Keep unconfirmed orders reserved, regardless of network delay.
        # Never expire risk by wall clock: a delayed IOC may still execute.
        # Release its remainder only after the venue confirms its ID is absent.
        # 2. Correct the parent's count: in the derisk (sell-down) phase it uses core_sent as
        #    "shares sent to sell", but an IOC may not fill, so count only what actually sold
        #    plus what is still in flight
        for sym, p in self.plans.items():
            if p.state == "derisk":
                f = self._inflight.get(sym)
                p.core_sent = p.core_sold + (f[1] if f and f[0] == "sell" else 0)
        # 3. Ask the parent's strategy first; if it has nothing, check the ② reaction guarantee
        if self.event2 is not None:
            self._last_market = market
            self.event2.note_quotes(market)
            own = self.event2.signal(market, portfolio)
        else:
            own = None
        sig, purpose = self._resumption_order(market, portfolio), "resume"
        if sig is None:
            sig = own if self.event2 is not None else super().on_tick(market, portfolio)
            purpose = "event2" if self.event2 is not None else self._plan_purpose(sig)
        if sig is None and (self.event_shorts or self.legacy_trim):
            sig, purpose = self._extension_entry(market, portfolio)
        if sig is None and TRADER_LIQUIDATE_LEGACY and self._week5_active:
            sig, purpose = self._liquidate_signal(market, portfolio), "liquidate"
        if sig is None:
            sig, purpose = self._react(market, portfolio), "react"
        if sig is not None:
            self._purpose[sig.symbol] = purpose
        if self._maker:
            # A resting maker order never delays urgent work: an urgent signal, a halted symbol or a changed
            # plan cancels it now (the slot frees after the cancel-twice terminal confirmation).
            if (sig is not None and sig.symbol not in self._maker and purpose not in ("react", "resume", None)
                    and self._exec_class(sig) == "taker"):
                self._maker_cancel_all("urgent " + sig.symbol)
            for sym, m in self._maker.items():
                p = self.plans.get(sym)
                if (p is None or p.state != m["state"] or sym in self._halted_symbols
                        or (sig is not None and sig.symbol == sym and self._exec_class(sig) == "taker")):
                    m["cancel"] = True
        # 4. An order for this symbol is still in flight → wait for its fill (never double-send)
        if sig is None or sig.symbol in self._inflight or sig.symbol in self._halted_symbols:
            return None
        return sig

    def _plan_purpose(self, sig) -> str | None:
        """Which parent-plan leg produced sig (used to attribute fills to lots)."""
        if sig is None:
            return None
        p = self.plans.get(sig.symbol)
        if sig.side == "sell":
            return "derisk" if p is not None and p.state == "derisk" else "plan_exit"
        return "plan_restore" if p is not None and p.state == "restore" else "plan_entry"

    def _plan_t0(self, sym: str) -> float | None:
        p = self.plans.get(sym)
        if p is not None:
            return p.t0
        ev = getattr(self.event2, "ev", {}) if self.event2 is not None else {}
        return getattr(ev.get(sym), "t0", None)

    def _protective_exit(self, market, portfolio):
        """Persistent, provenance-aware protective exits (team/inventory_risk_wk.py).

        1. Reconcile lots and pending exits to the authoritative exchange position (only with
           no order in flight, so no fill can be in transit).
        2. Evaluate each lot's category policy; a trigger latches an exit target that a later
           price recovery does not cancel, and drops plans that could rebuy.
        3. Send at most one marketable IOC sell for min(remaining target, position, 60).
        """
        bot = getattr(self, "_bot", None)
        if bot is None or not bot._has_server_snapshot:
            return None
        risk = self.risk
        for sym in list(self._refs):
            if self._venue_tick != getattr(self, "_hist_tick", None):
                risk.note_ref(sym, self._refs[sym])
        self._hist_tick = self._venue_tick
        bot._reconcile_risk()
        for sym in risk.evaluate(self._refs, skip=bot._entry_from_board):
            self.plans.pop(sym, None)               # no restore/entry may follow a trigger
            if self.event2 is not None:
                self.event2.ev.pop(sym, None)
        for sym in [k for k in self._stop_note if not k.startswith("buy:")]:
            if sym not in risk.exits:
                self._stop_note.pop(sym, None)
        if risk.exits and self._maker:
            self._maker_cancel_all("protective exit pending")
        chosen = None
        for sym in sorted(risk.exits):
            pos = int(portfolio.positions.get(sym, 0))
            qty = min(risk.remaining(sym), pos, MAX_CHUNK)
            ref = self._refs.get(sym, 0.0)
            if qty <= 0:
                self._note_stop(sym, pos, "no sellable quantity in the authoritative position")
                continue
            if sym in self._halted_symbols:
                self._note_stop(sym, qty, "symbol halted")
                continue
            if self._inflight:
                self._note_stop(sym, qty, "waiting for terminal confirmation of " + ",".join(sorted(self._inflight)))
                continue
            bid = market.best_bid(sym)
            if not ref or not bid or not math.isfinite(bid) or not .94 * ref <= bid <= 1.06 * ref:
                self._note_stop(sym, qty, "no bid" if not bid else "best bid outside 6% of venue ref")
                continue
            chosen = Signal(symbol=sym, side="sell", quantity=qty, price=round(max(.94 * ref, bid * .995), 2))
            break
        risk.save()
        return chosen

    # ── Short-selling / legacy-overshoot extensions (default off) ──────────

    def _extension_plans(self, event: str, data: dict) -> None:
        ov = float(data.get("overshoot") or self.overshoot)
        ramp_s = max(1, int(data.get("ramp_ticks") or self.ramp_ticks)) * 1.0
        if event == "CALENDAR_EVENT":
            items = [(s, float(data.get("pct") or 0.0)) for s in data.get("affected") or []]
        else:
            items = []
            for s in data.get("affected") or []:
                pre, tgt = self._refs.get(s) or self._mids.get(s), (data.get("prices") or {}).get(s)
                if pre and tgt and abs(float(tgt) / pre - 1.0) <= MAX_SHOCK_PCT:
                    items.append((s, float(tgt) / pre - 1.0))
        cost = 2 * self.taker
        n = max(1, len(items))
        for sym, pct in items:
            pre = self._mids.get(sym)
            if not pre or sym in NON_SHARE_SYMBOLS or sym in self.risk.exits or sym in self.risk.exited_at:
                continue
            if (self.event_shorts and pct < 0 and (ov - SHORT_ENTRY_FRAC) * abs(pct) >= SHORT_EDGE_MULT * cost
                    and ov * abs(pct) < SHORT_MAX_SCRIPTED_MOVE and sym not in self._halted_symbols):
                room = (TRADER_SHORT_ROOM or self.active_room or 12_000.0) / n
                self.shorts[sym] = dict(pre=pre, pct=pct, ov=ov, t0=self.now(), ramp_s=ramp_s, state="enter",
                                        target=max(0, min(SEAT_POSITION_CAP, int(room / pre))), held=0, entry_px=0.0)
                logging.info("SHORT PLAN %s pct=%+.2f%% target=%d", sym, 100 * pct, self.shorts[sym]["target"])
            if self.legacy_trim and pct > 0 and (RIDE_TAKE * ov - 1) * pct >= TRIM_EDGE_MULT * self.taker:
                self.trims[sym] = dict(pre=pre, pct=pct, ov=ov, t0=self.now(), ramp_s=ramp_s)
                logging.info("LEGACY TRIM PLAN %s pct=%+.2f%%", sym, 100 * pct)

    def _liquidate_signal(self, market, portfolio):
        """Research option E: sell initial (legacy/endowed/IPO) inventory in a graded week, never buying it back,
        to free cash and gross for the event strategy. Skips symbols with a live plan (the plan owns them)."""
        for sym in sorted(self.risk.lots):
            if sym in self.plans or sym in self.shorts or sym in self._inflight or sym in self._halted_symbols:
                continue
            # legacy + endowed only: IPO allocations keep their own (profitable) path and are often mispriced vs a
            # stale ref right after listing (venue LULD rejects observed on dev6)
            q = min(self.risk.qty(sym, (LEGACY, ENDOWMENT)), int(portfolio.positions.get(sym, 0)), MAX_CHUNK)
            bid, ref = market.best_bid(sym), self._refs.get(sym)
            if q > 0 and bid and ref and .97 * ref <= bid <= 1.03 * ref:   # well inside the venue's 8 % LULD band
                return Signal(symbol=sym, side="sell", quantity=q, price=round(bid * 0.995, 2))
        return None

    def _mid(self, market, sym):
        bid, ask = market.best_bid(sym), market.best_ask(sym)
        return (bid + ask) / 2 if (bid and ask) else self._mids.get(sym)

    def _short_cover(self, market, portfolio):
        """Risk-reducing, ahead of every entry: cover event shorts at target/ramp end/squeeze, and ANY short in a
        share symbol that has no live plan (restart, week change, unknown origin)."""
        now = self.now()
        syms = set(self.shorts) | {s for s, q in portfolio.positions.items() if q < 0 and s not in NON_SHARE_SYMBOLS}
        for sym in sorted(syms):
            pos = int(portfolio.positions.get(sym, 0))
            sp = self.shorts.get(sym)
            if pos >= 0:
                if sp is not None and sp["state"] == "hold":
                    self.shorts.pop(sym, None)       # covered
                continue
            if sym in self._halted_symbols:
                continue
            mid = self._mid(market, sym)
            if sp is None:
                reason = "orphan short (no live plan)"
            else:
                trough = sp["pre"] * (1 + sp["ov"] * sp["pct"])
                age = now - sp["t0"]
                if sp["entry_px"] and mid and mid >= sp["entry_px"] * (1 + SHORT_SQUEEZE * abs(sp["pct"])):
                    reason = "squeeze stop"
                elif mid and mid <= trough * 1.002:
                    reason = "trough target"
                elif age >= sp["ramp_s"]:
                    reason = "ramp end"
                else:
                    continue
                sp["state"] = "hold"
            ref = self._refs.get(sym) or mid
            ask = market.best_ask(sym)
            if not ref or not ask or not .94 * ref <= ask <= 1.06 * ref:
                # One-sided / torn book (e.g. just after a halt): an IOC cannot fill and would burn the message
                # quota. Wait for a real ask within 6 % of the venue ref; the short stays flagged for cover.
                why = "waiting for an ask within 6% of ref (" + reason + ")"
                if self._stop_note.get("cover:" + sym) != why:
                    self._stop_note["cover:" + sym] = why
                    logging.warning("SHORT COVER PENDING %s qty=%d — %s", sym, -pos, why)
                continue
            px = min(ask * 1.005, ref * 1.06)
            if self._stop_note.get("cover:" + sym) != reason:
                self._stop_note["cover:" + sym] = reason
                logging.warning("SHORT COVER %s qty=%d — %s", sym, -pos, reason)
            return Signal(symbol=sym, side="buy", quantity=min(-pos, MAX_CHUNK), price=round(px, 2))
        return None

    def _extension_entry(self, market, portfolio):
        now = self.now()
        nw = portfolio.net_worth(market) if hasattr(portfolio, "net_worth") else 0.0
        for sym, sp in list(self.shorts.items()):
            if sp["state"] != "enter":
                continue
            pos = int(portfolio.positions.get(sym, 0))
            age = now - sp["t0"]
            if (age > sp["ramp_s"] * 0.5 or not self._shorts_allowed or sym in self._ssr
                    or sym in self._halted_symbols or sym in self.risk.exits):
                sp["state"] = "hold" if sp["held"] > 0 else "done"
                if sp["state"] == "done":
                    self.shorts.pop(sym, None)
                continue
            if pos > 0 or sym in self._inflight:
                continue                              # inventory first (the FADE derisk sells it)
            want = sp["target"] - sp["held"]
            floor = sp["pre"] * (1 + SHORT_ENTRY_FRAC * sp["pct"])
            bid = market.best_bid(sym)
            if want <= 0 or not bid or bid < floor:
                continue
            qty = min(want, MAX_CHUNK, _depth_bids(market, sym, floor))
            if qty > 0:
                return Signal(symbol=sym, side="sell", quantity=qty, price=round(floor, 2)), "short_entry"
        for sym, tp in list(self.trims.items()):
            if now - tp["t0"] > tp["ramp_s"] * 1.5:
                self.trims.pop(sym, None)
                continue
            take = tp["pre"] * (1 + RIDE_TAKE * tp["ov"] * tp["pct"])
            mid, bid = self._mid(market, sym), market.best_bid(sym)
            pos = int(portfolio.positions.get(sym, 0))
            qty = min(self.risk.qty(sym, INITIAL), pos, MAX_CHUNK)
            if qty <= 0:
                self.trims.pop(sym, None)
                continue
            if sym in self._inflight or not mid or not bid or mid < take:
                continue
            return Signal(symbol=sym, side="sell", quantity=qty, price=round(max(bid * 0.995, tp["pre"]), 2)), "legacy_trim"
        return None, None

    # ── Round II execution helpers ─────────────────────────────────────────

    def _maker_cancel_all(self, reason: str) -> None:
        for sym, m in self._maker.items():
            if not m["cancel"]:
                m["cancel"] = True
                logging.info("MAKER PREEMPT %s — %s", sym, reason)

    def _exit_reason(self, p) -> str:
        """Why the parent's hold state wants out: 'stop' is urgent, 'target'/'time' are not."""
        m = self._last_mkt
        bid, ask = (m.best_bid(p.symbol), m.best_ask(p.symbol)) if m is not None else (None, None)
        mid = (bid + ask) / 2 if (bid and ask) else self._mids.get(p.symbol, 0.0)
        if p.mode == "ride":
            stop = p.entry_px * (1 - abs(p.pct) / 2) if p.entry_px else 0.0
            take = p.pre * (1 + RIDE_TAKE * p.overshoot * p.pct)
            return "stop" if mid <= stop else "target" if mid >= take else "time"
        stop = p.entry_px * (1 - FADE_STOP) if p.entry_px else 0.0
        return "stop" if mid <= stop else "target" if mid >= p.pre else "time"

    def _exec_class(self, sig) -> str:
        """'maker' (rest passively, bounded) or 'taker' (IOC). Default execution 'ioc' is always taker."""
        mode = self.execution
        if mode == "ioc":
            return "taker"
        sym = sig.symbol
        purpose, p = self._purpose.get(sym), self.plans.get(sym)
        if p is None or purpose not in ("plan_entry", "plan_exit", "plan_restore") or sym in self.risk.exits:
            return "taker"                       # protective exits, derisk, resume, react: always IOC
        tried = self._maker_tried.get((sym, sig.side))
        if (mode != "maker_entry" and tried is not None and self.now() - tried < MAKER_FALLBACK_S
                and sym not in self._maker):
            return "taker"                       # adaptive fallback: the maker attempt ended, finish by IOC
        if purpose == "plan_exit":
            return "taker" if mode == "maker_entry" or self._exit_reason(p) == "stop" else "maker"
        if p.mode == "ride":
            if mode == "maker_entry" or (mode == "maker_hybrid" and abs(p.pct) < MAKER_HIGH_CONVICTION):
                return "maker"
            return "taker"
        return "maker"                           # FADE trough entry / core buy-back

    def _room_mult(self, sym: str) -> float:
        p = self.plans.get(sym)
        if p is None:
            return 1.0
        if not self.conviction_room:
            return self._vol_mult(sym)
        a = abs(p.pct)
        m = TRADER_CONVICTION_MULTS
        mult = m[0] if a < 0.02 else m[1] if a < 0.04 else m[2] if a < 0.06 else m[3]
        return mult * self._vol_mult(sym)

    def _vol_mult(self, sym: str) -> float:
        if not TRADER_VOL_SIZING:
            return 1.0
        sig = self.risk.sigma(sym)
        others = [x for x in (self.risk.sigma(s) for s in self._refs) if x]
        if not sig or not others:
            return 1.0
        med = sorted(others)[len(others) // 2]
        return max(0.5, min(2.0, med / sig))

    def _note_entry_block(self, sym: str, reason: str) -> None:
        key = "buy:" + sym
        if self._stop_note.get(key) != reason:
            self._stop_note[key] = reason
            logging.info("RISK ENTRY BLOCKED %s — %s", sym, reason)

    def _note_stop(self, sym: str, qty: int, reason: str) -> None:
        """A pending protective exit could not be sent: say exactly why (once per reason)."""
        if self._stop_note.get(sym) != reason:
            self._stop_note[sym] = reason
            logging.warning("RISK STOP EXIT PENDING %s qty=%d NOT YET PROTECTED — %s", sym, int(qty), reason)

    def _step(self, plan, market, portfolio, nw, halted):
        bot = getattr(self, "_bot", None)
        done = self.risk.exited_at.get(plan.symbol)
        if plan.symbol in self.risk.exits or (done is not None and plan.t0 <= done):
            plan.state = "done"                  # the protective exit owns this symbol / stale plan
            return None, 0.0
        if (plan.symbol in self._halted_symbols or self._market_halted or
                (bot is not None and plan.symbol in bot._entry_from_board)):
            return None, 0.0
        return super()._step(plan, market, portfolio, nw, halted)

    def _restore(self, p, market, portfolio, owed: int):
        """The parent's unconditional core buy-back, unless disabled (TRADER_RESTORE_CORE=0)."""
        if not self.restore_core:
            p.state = "done"
            return None, 0.0
        return super()._restore(p, market, portfolio, owed)

    def _size(self, sym: str, px: float, nw: float, pos: int) -> int:
        """The parent's size, capped so the seat never exceeds its share of the team limit."""
        base = super()._size(sym, px, nw, pos)
        if TRADER_VOL_SIZING:
            base = int(base * self._vol_mult(sym))       # volatility-adjusted share count (fixed-dollar if off)
        return max(0, min(base, SEAT_POSITION_CAP - max(pos, 0)))

    def _resumption_order(self, market, portfolio):
        """Prove the order path reopened without violating the Week 5 8% LULD collar.

        The pre-halt order book can be stale. Prefer a marketable 1-share IOC
        only when its price is within 6% of the venue reference. Otherwise send
        a passive IOC at 99% of the reference, which can ACK without filling.
        The final outbound risk guard still enforces cash / position / exposure.
        """
        if self.now() < self._resume_retry_after:
            return None
        for sym in sorted(self._resume_pending - self._resume_sent):
            if sym in self._halted_symbols or sym in self._inflight:
                continue
            if ((sym in self.risk.exits or sym in self.risk.exited_at)
                    and int(portfolio.positions.get(sym, 0)) <= 0):
                self._resume_pending.discard(sym)   # a probe would be a blocked buy: never starve others
                continue
            bot = getattr(self, "_bot", None)
            if bot is not None and sym in bot._entry_from_board:
                continue
            ref = float(self._refs.get(sym) or market.mid_price(sym) or 0.0)
            if ref <= 0:
                continue
            # A reducing sell remains eligible at a full share/notional cap
            # or at the cash/equity entry floor. Prefer it for resumption.
            if int(portfolio.positions.get(sym, 0)) > 0:
                bid = market.best_bid(sym)
                price = (round(bid * .999, 2) if bid and .94 * ref <= bid <= 1.055 * ref
                         else round(ref * 1.01, 2))
                return Signal(symbol=sym, side="sell", quantity=1, price=price)
            ask = market.best_ask(sym)
            price = round(ask * 1.001, 2) if ask and 0.94 * ref <= ask <= 1.055 * ref else None
            if price and price <= 1.065 * ref and portfolio.can_buy(sym, 1, price * 1.01):
                return Signal(symbol=sym, side="buy", quantity=1, price=price)
            bid = market.best_bid(sym)
            if bid and int(portfolio.positions.get(sym, 0)) > 0 and 0.94 * ref <= bid <= 1.055 * ref:
                return Signal(symbol=sym, side="sell", quantity=1,
                              price=round(max(0.94 * ref, bid * 0.999), 2))
            # When the book is torn by the halt, an accepted passive IOC
            # is safer than blindly crossing a stale quote.
            price = round(ref * 0.99, 2)
            if price > 0 and portfolio.can_buy(sym, 1, price * 1.01):
                return Signal(symbol=sym, side="buy", quantity=1, price=price)
        return None

    def _react(self, market, portfolio):
        """② A 1-share bid well under the market for an event nothing else answered
        within REACT_AFTER_TICKS venue ticks."""
        now = self._venue_tick
        for t, syms in self._unanswered:
            if now - t < REACT_AFTER_TICKS:
                continue                    # too early: the parent may still trade it
            for sym in sorted(syms):
                if self._market_halted or sym in self._halted_symbols:
                    continue
                if sym in self.risk.exits or sym in self.risk.exited_at:
                    continue                         # no automatic reaction bid after a protective exit
                bot = getattr(self, "_bot", None)
                if bot is not None and sym in bot._entry_from_board:
                    continue
                ref = market.best_bid(sym) or self._mids.get(sym)
                if ref and portfolio.can_buy(sym, 1, ref):
                    return Signal(symbol=sym, side="buy", quantity=1,
                                  price=round(ref * (1 - REACT_BID_DISCOUNT), 2))
        return None

    # ------------------------------------------------------------------
    # Order callbacks (called by _Bot)
    # ------------------------------------------------------------------

    def on_sent(self, sig: Signal) -> None:
        """The order really went out → mark it in flight."""
        self._inflight[sig.symbol] = [sig.side, sig.quantity, self.now()]
        self._order_purpose[sig.symbol] = self._purpose.get(sig.symbol, "unknown")
        e = self.risk.exits.get(sig.symbol)
        if e is not None and sig.side == "sell":
            e["state"] = "EXITING"
            self.risk.dirty = True

    def on_terminal(self, symbol: str) -> None:
        """The venue confirmed the IOC is finished: free the slot, keep any exit pending."""
        self._inflight.pop(symbol, None)
        self._order_purpose.pop(symbol, None)
        m = self._maker.pop(symbol, None)
        if m is not None:
            self._maker_tried[(symbol, m["side"])] = self.now()
        e = self.risk.exits.get(symbol)
        if e is not None:
            e["state"] = "TRIGGERED"
            self.risk.dirty = True
        self.risk.save()

    def on_fill(self, side: str, symbol: str, quantity: int, price: float) -> None:
        """One of our orders traded (one order may fill in several pieces)."""
        if self.event2 is not None:
            self.event2.on_fill(side, symbol, quantity, price)
        purpose = self._order_purpose.get(symbol)
        sp = self.shorts.get(symbol)
        if sp is not None and purpose == "short_entry" and side == "sell":
            sp["entry_px"] = (sp["entry_px"] * sp["held"] + price * quantity) / (sp["held"] + quantity)
            sp["held"] += quantity
        elif sp is not None and side == "buy":
            sp["held"] = max(0, sp["held"] - quantity)
        if side == "buy":
            # Only the part of a buy that ends above zero is a long lot (a short cover is not inventory).
            pf = getattr(getattr(self, "_bot", None), "portfolio", None)
            before = int(pf.positions.get(symbol, 0)) if pf is not None else 0
            longq = max(0, before + quantity) - max(0, before)
            p = self.plans.get(symbol)
            owed = max(0, p.core_sold - p.core_back) if p is not None and purpose in ("plan_entry", "plan_restore") else 0
            back = min(longq, owed)                  # the parent books these as restored core
            self.risk.add(symbol, back, RESTORED, price)
            self.risk.add(symbol, longq - back, STRATEGY, price)
        else:
            self.risk.on_sell_fill(symbol, quantity, purpose)
        self.risk.save()
        super().on_fill(side, symbol, quantity, price)   # the parent updates its plan's share count
        f = self._inflight.get(symbol)
        if f and f[0] == side:
            f[1] -= quantity                 # take the filled part off the in-flight quantity
            if f[1] <= 0:
                f[1] = 0  # retain the slot until terminal confirmation
                # del self._inflight[symbol]   # fully filled → this symbol may send its next order

    def on_reconnect(self) -> None:
        """Avoid stale halt locks if TRADING_RESUMED occurred while disconnected."""
        self._inflight.clear()
        self._order_purpose.clear()
        self._maker.clear()                          # the venue sweeps resting orders on disconnect/reconnect
        for e in self.risk.exits.values():
            e["state"] = "TRIGGERED"                 # an exit survives the reconnect, re-sized on resync
        self._resume_sent.clear()
        self._short_gate_known = False      # SSR/halt state may have changed while disconnected
        self._shorts_allowed = False
        if self._halted_symbols:
            self._resume_pending.update(self._halted_symbols)
            self._resume_retry_after = self.now() + 5.0
        # Preserve known halts across connection loss. A replayed market state
        # or TRADING_RESUMED is authoritative; connection is not resumption.
        # New socket first waits for a fresh portfolio and book snapshot.


    def run(self) -> None:
        """Connect and trade; log to the terminal (coloured) AND to logs/<seat>_<time>.log (plain)."""
        self._seat_lock = acquire_seat_lock(_config.TEAM_ID)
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

    def __init__(self, refs: dict[str, float]) -> None:
        super().__init__()
        self._refs = refs

    def update_book(self, snapshot: BookSnapshot) -> None:
        super().update_book(snapshot)
        if snapshot.ref_price:
            self._refs[snapshot.symbol] = snapshot.ref_price


class _Bot(_AdaptedTraderBot):
    """The stock plumbing, changed where it would cause a reject or lose state."""

    auction = False     # True = an auction is running, send nothing

    def __init__(self, owner: MyTrader) -> None:
        super().__init__(owner)
        owner._portfolio = self.portfolio   # lets on_ipo read cash and positions
        owner._bot = self
        self._state_path = STATE_DIR / f"{_config.TEAM_ID}.json"
        self.ledger = Ledger.load(self._state_path)
        owner.risk.path = STATE_DIR / f"{_config.TEAM_ID}_risk.json"
        owner.risk.load()                            # persistent lots + exits survive restarts
        self.rejects = 0
        self._connects = 0
        self._resync = False        # next PortfolioUpdate / leaderboard row: rebuild the books from the exchange
        self._has_server_snapshot = False  # don't trust the SDK's placeholder $100k on live connect
        self._first_book = False    # next BookSnapshot: log that the book was rebuilt
        self._closing = False       # next PortfolioUpdate / leaderboard row after the close: reconcile
        self._last_row: dict | None = None   # our latest leaderboard row = what the dashboard shows
        self._unknown_tags: set[str] = set()  # message types outside the union, logged once each
        self._ipo_pending: set[str] = set()
        self._ipo_prices: dict[str, float] = {}
        self._inferred_cash_adjustments = 0.0
        self._accrual_tick: int | None = None   # venue tick of the last row whose positions matched ours
        self._entry_from_board: set[str] = set()   # symbols whose entry the next leaderboard row sets
        self._t0 = time.monotonic()
        self._dropped = False
        self._acked_orders = set()
        self._terminal_orders = {}
        self._swallow_nf: set[str] = set()   # second ORDER_NOT_FOUND of a cancel-twice handshake
        self._seen_trades = set()
        self._snapshot_at = 0.0
        self._board_tick = -1
        self._between_sessions = False   # known closed / pre-open: the only time grants arrive

    # ── Connection: exponential backoff + jitter ─────────────────────────

    async def run(self) -> None:
        """Connect and trade; on any drop, reconnect with exponential backoff."""
        delay = BACKOFF_MIN_S
        while True:
            up_since = time.monotonic()
            try:
                await self.connect()                            # sends the Handshake
                self._connects += 1
                logging.info("CONNECT #%d as %s", self._connects, _config.TEAM_ID)
                self._session_open = False                      # the exchange re-sends SESSION_OPEN to late joiners
                self.market = _RefMarket(self._owner._refs)     # the old book is stale: rebuild from new snapshots
                self._owner.on_reconnect()
                self._resync = self._first_book = True
                self._has_server_snapshot = False
                self._terminal_orders.clear()
                self._swallow_nf.clear()
                self._board_tick = -1
                self._between_sessions = False       # unknown after a gap: unexplained = uncertain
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
            received_ns = time.perf_counter_ns()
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
            if hasattr(self, '_observe_wire'):
                self._observe_wire(msg, received_ns)
            if isinstance(msg, BookSnapshot):
                self.market.update_book(msg)
                if self._first_book:
                    self._first_book = False
                    logging.info("RESYNC book from first snapshot (%s bid %s ask %s)",
                                 msg.symbol, self.market.best_bid(msg.symbol),
                                 self.market.best_ask(msg.symbol))
            elif isinstance(msg, TradeExecution):
                self.market.update_trade(msg)
                self._on_trade(msg)
            elif isinstance(msg, PortfolioUpdate):
                if msg.team_id != _config.TEAM_ID:
                    continue
                self.portfolio.apply_server_update(msg)
                self._on_portfolio(msg)
            elif isinstance(msg, SessionEvent):
                await self._on_session_event(msg)
            elif isinstance(msg, OrderAck):
                if msg.team_id != _config.TEAM_ID:
                    continue
                if msg.order_id in self._acked_orders:
                    continue
                self._acked_orders.add(msg.order_id)
                if hasattr(self, '_on_ack_observed'):
                    self._on_ack_observed(msg)
                self._terminal_orders[msg.order_id] = msg.symbol
                m = self._owner._maker.get(msg.symbol)
                if m is not None and m["oid"] is None:
                    # Resting maker order: keep it working until its deadline / fill / pre-emption.
                    m["oid"] = msg.order_id
                    m["deadline"] = self._owner.now() + MAKER_WAIT_S
                else:
                    # Same socket requests are processed serially. IOC has finished
                    # matching before this cancel is handled. ORDER_NOT_FOUND for
                    # this exact ID proves all its fill messages preceded the reply.
                    await self._send(CancelOrder(team_id=_config.TEAM_ID,
                        symbol=msg.symbol, order_id=msg.order_id))
                self._owner._unanswered = [
                    (tick, symbols) for tick, symbols in self._owner._unanswered
                    if msg.symbol not in symbols
                ]
                if msg.symbol in self._owner._resume_sent:
                    self._owner._resume_sent.discard(msg.symbol)
                    self._owner._resume_pending.discard(msg.symbol)
                    logging.info("RISK RESUME CONFIRMED %s via post-resume order ACK", msg.symbol)
                logging.info("ACK %s %s %d %s @ %.2f", msg.order_id[:8],
                             msg.side, msg.quantity, msg.symbol, msg.price)
            elif isinstance(msg, ErrorMsg):
                if self._confirm_terminal(msg):
                    continue
                self._has_server_snapshot = False
                for sym in sorted(set(self._owner._inflight) & set(self._owner.risk.exits)):
                    logging.error("RISK STOP EXIT REJECTED %s [%s] %s — position NOT protected; "
                                  "retry only after reconnect + authoritative resync", sym, msg.code, msg.message)
                    self._owner._stop_note.pop(sym, None)
                if self._ws is not None:
                    await self._ws.close()
                self.rejects += 1
                logging.warning("REJECT #%d [%s] %s", self.rejects, msg.code, msg.message)
                # An IOC reject has no order_id on the wire. Permit a later
                # resumption retry rather than claiming the rejected probe
                # established that trading reopened.
                self._owner._resume_sent.clear()
                if self._owner._resume_pending:
                    self._owner._resume_retry_after = self._owner.now() + 5.0
            elif isinstance(msg, Leaderboard):
                self._on_leaderboard(msg)
            if self._owner._maker:
                await self._service_maker()
            if hasattr(self, '_after_wire'):
                await self._after_wire(msg)

    async def _service_maker(self) -> None:
        """End a resting maker order: deadline, full fill, pre-emption, auction or halt.

        A successful cancel produces no message, so cancel twice: the second ORDER_NOT_FOUND proves the
        order is gone and every fill preceded it (same-socket serial processing). If the first cancel already
        finds nothing, that reply confirms the terminal state and the second one is swallowed."""
        now = self._owner.now()
        for sym, m in list(self._owner._maker.items()):
            if m["oid"] is None or m.get("cancel_sent"):
                continue
            f = self._owner._inflight.get(sym)
            if (m["cancel"] or now >= m["deadline"] or self.auction or sym in self._owner._halted_symbols
                    or self._owner._market_halted or (f is not None and f[1] <= 0)):
                m["cancel_sent"] = True
                self._swallow_nf.add(m["oid"])
                for _ in range(2):
                    await self._send(CancelOrder(team_id=_config.TEAM_ID, symbol=sym, order_id=m["oid"]))
                logging.info("MAKER END %s %s — %s", sym, m["oid"][:8],
                             "pre-empted" if m["cancel"] else "filled" if (f is not None and f[1] <= 0) else "deadline")

    def _confirm_terminal(self, msg):
        if msg.code != "ORDER_NOT_FOUND":
            return False
        for oid, sym in list(self._terminal_orders.items()):
            if repr(oid) in msg.message:
                self._terminal_orders.pop(oid)
                self._owner.on_terminal(sym)
                logging.info("IOC COMPLETE %s %s", sym, oid[:8])
                return True
        for oid in list(self._swallow_nf):
            if repr(oid) in msg.message:
                self._swallow_nf.discard(oid)        # the expected second reply of a cancel-twice
                return True
        return False

    def _on_trade(self, msg: TradeExecution) -> None:
        """A trade printed. If it is ours: books first (authoritative), then patch
        the SDK portfolio at once.

        The exchange's PortfolioUpdate lags by a few ticks; without the patch the
        next sell would be sized on a stale position and could turn into a short.
        """
        me = _config.TEAM_ID
        if msg.trade_id in self._seen_trades:
            return
        if me not in (msg.buyer_id, msg.seller_id):
            return                               # someone else's trade
        self._seen_trades.add(msg.trade_id)
        side = "buy" if msg.buyer_id == me else "sell"
        # The stock _on_trade only logs (with fee / 2, which is wrong: fee is the
        # full taker fee) and calls on_fill — so call on_fill directly instead
        self._owner.on_fill(side, msg.symbol, msg.quantity, msg.price)
        fee = msg.fee if msg.taker_id == me else (-msg.maker_rebate if msg.maker_id == me else 0.0)
        self.ledger.apply_fill(side, msg.symbol, msg.quantity, msg.price, fee)
        d = msg.quantity if side == "buy" else -msg.quantity
        self.portfolio.positions[msg.symbol] = self.portfolio.positions.get(msg.symbol, 0) + d
        self.portfolio.cash -= d * msg.price + fee
        refs = self._owner._refs
        logging.info("FILL %s %d %s @ %.2f (fee %.2f) → %s · %s", side, msg.quantity, msg.symbol,
                     msg.price, fee, self.ledger.position_line(msg.symbol, refs),
                     self.ledger.summary(refs))

    def _reconcile_risk(self) -> None:
        """Lots and exits follow the authoritative snapshot; never while a fill may be in transit."""
        if self._resync or not self._has_server_snapshot or self._owner._inflight:
            return
        self._owner.risk.reconcile(self.portfolio.positions, self._owner._refs,
                                   between_sessions=self._between_sessions,
                                   hints={s: ("IPO", px) for s, px in self._ipo_prices.items()},
                                   skip=self._entry_from_board)
        self._owner.risk.save()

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
            self._owner.risk.add(sym, qty, "IPO", offer)
            self._ipo_pending.discard(sym)
            self._ipo_prices.pop(sym, None)
            self._entry_from_board.discard(sym)
            logging.info("IPO ALLOCATED %d %s @ %.2f", qty, sym, offer)

    def _on_portfolio(self, msg: PortfolioUpdate) -> None:
        """Recover state, book confirmed IPO allocations and starting grants."""
        if msg.team_id != _config.TEAM_ID:
            return
        self._snapshot_at = time.monotonic()
        state = self._update_state(msg)
        self._has_server_snapshot = True
        self.portfolio.apply_server_update(msg)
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
                self._owner.risk.add(sym, qty, "ENDOWMENT", self._owner._refs.get(sym, 0.0))
                self._entry_from_board.add(sym)
            logging.info("GRANT starting shares: %s", moved)
        self._reconcile_risk()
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
        if msg.tick < self._board_tick:
            return
        self._board_tick = msg.tick
        self._owner._venue_tick = msg.tick
        for board in (msg.traders, msg.brokers):     # each list is sorted by net worth
            rank = next((i for i, e in enumerate(board, 1)
                         if e.get("team_id") == _config.TEAM_ID), None)
            if rank is not None:
                row = board[rank - 1]
                break
        else:
            return
        self._snapshot_at = time.monotonic()
        self._last_row = row
        self._has_server_snapshot = True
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
        log_state(_config.TEAM_ID, self.portfolio.positions, self._owner._refs,
                  self.portfolio.cash, self.portfolio._net_worth, msg.traders + msg.brokers)
        state = self._row_state(row)
        if self._resync:
            self._sync("leaderboard", state)
            self._accrual_tick = msg.tick           # books adopted from this row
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
        # A residual is non-trade only if the row's positions equal ours: every
        # fill moves a position, so a fill still in transit makes them differ.
        # (Gating on "no order in flight" instead skipped every row of a
        # back-to-back order burst; the interest piled up past the per-row
        # bound and was never absorbed again.) The bound is per venue tick,
        # times the ticks since the last row whose positions agreed.
        gap = state["cash"] - self.ledger.cash
        trade_books_agree = ({s: q for s, q in state["positions"].items() if q}
                             == {s: q for s, q in self.ledger.positions.items() if q})
        ticks = 1 if self._accrual_tick is None else max(1, msg.tick - self._accrual_tick)
        limit = max(ACCRUAL_MAX_ABS, ACCRUAL_MAX_FRAC * abs(self.ledger.cash)) * ticks
        if trade_books_agree:
            self._accrual_tick = msg.tick
        if gap and trade_books_agree and abs(gap) <= limit:
            self._inferred_cash_adjustments += gap
            logging.info(
                "INFERRED_CASH_ADJUSTMENT delta=%+.4f cumulative_this_run=%+.4f "
                "source=snapshot_residual (not independently verified interest)",
                gap, self._inferred_cash_adjustments,
            )
            self.ledger.accrue(gap)
        self._reconcile_risk()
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
        cash_before = self.ledger.cash
        diffs = self.ledger.sync_from(marks=self._owner._refs, **state)
        adopted = self.ledger.cash - cash_before

        entries = state.get("avg_cost") or {}
        self._entry_from_board.update(
            set(self.ledger.positions) - set(entries)
        )
        self._entry_from_board.difference_update(entries)

        self._resync = False
        self._accrual_tick = None
        self._reconcile_risk()                       # adopt / restore risk state before any order
        if diffs:
            logging.info("RESYNC from %s — adopted %d difference(s):\n%s", source, len(diffs),
                         "\n".join(f"    {d}" for d in diffs))
        else:
            logging.info("RESYNC from %s — books already agree", source)
        logging.info("RESYNC_CASH_ADOPTED source=%s delta=%+.4f (venue cash taken as authoritative)", source, adopted)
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
            await self._check_stalled()
            if now - last >= STATUS_EVERY_S:
                last = now
                risk = self._owner.risk
                for sym in sorted(risk.exits):
                    logging.warning("RISK STOP EXIT PENDING %s remaining=%d position=%d NOT YET PROTECTED (status)",
                                    sym, risk.remaining(sym), int(self.portfolio.positions.get(sym, 0)))
                refs = self._owner._refs
                logging.info("RISK_BUDGET lots=%s strategy_stop_risk=%.2f room=%.2f uncertain=%s state_ok=%s",
                             risk.summary(refs), risk.strategy_risk(refs),
                             risk.budget_room(refs, self.portfolio.net_worth(self.market) or 0.0),
                             sorted(risk.uncertain), risk.state_ok)
                risk.save()
                if self._resync:
                    logging.info("BOOKS · %s", self._check())
                else:
                    self.ledger.seed_missing_entries(self._owner._refs)
                    self._log_books()
                    self.ledger.save(self._state_path)
            if DROP_AFTER_S and not self._dropped and now - self._t0 >= DROP_AFTER_S:
                self._dropped = True
                logging.warning("INDUCED DROP after %.0fs — closing the socket", DROP_AFTER_S)
                await self._ws.close()

    async def _check_stalled(self) -> None:
        """The single in-flight slot must not starve a protective exit forever.

        Normal release is the venue's ORDER_NOT_FOUND for the post-ACK cancel. If that
        never arrives, do not guess the outcome by wall clock: drop the socket, so the
        reconnect waits for an authoritative snapshot before anything is sent again.
        """
        now = self._owner.now()
        stale = {s: f for s, f in self._owner._inflight.items() if now - f[2] > INFLIGHT_STALL_S}
        if stale and self._ws is not None:
            logging.error("RISK ORDER STALLED %s without terminal confirmation for >%.0fs — "
                          "forcing reconnect + authoritative resync", sorted(stale), INFLIGHT_STALL_S)
            await self._ws.close()

    # ── Orders and session events ─────────────────────────────────────────

    async def _place_order(self, signal: Signal) -> None:
        """Apply final position guards, then send a typed IOC order."""
        inventory_exit = (signal.symbol in self._owner.risk.exits
                          and signal.side == "sell"
                          and self.portfolio.positions.get(signal.symbol, 0) > 0)
        short_cover = (signal.side == "buy" and self.portfolio.positions.get(signal.symbol, 0) < 0
                       and self._owner._purpose.get(signal.symbol) == "short_cover")
        inventory_exit = inventory_exit or short_cover     # risk-reducing: same exemptions as protective exits
        guards = (
            ("auction", self.auction),
            ("inactive week", not self._owner._week5_active and not inventory_exit),
            ("session not open", not self._session_open),
            ("resync pending", self._resync),
            ("first book pending", self._first_book),
            ("basis pending from leaderboard", signal.symbol in self._entry_from_board),
            ("futures", signal.symbol in NON_SHARE_SYMBOLS),   # share-only ledger/risk cannot account them
            ("market halt", self._owner._market_halted),
            ("symbol halt", signal.symbol in self._owner._halted_symbols),
            ("no server snapshot", not self._has_server_snapshot),
            ("stale snapshot", time.monotonic() - self._snapshot_at > 10.0),
            ("account liquidated", getattr(self.portfolio, "liquidated", False)),
            ("order in flight", bool(self._owner._inflight)),
        )
        blocked = next((name for name, hit in guards if hit), None)
        if blocked:
            if inventory_exit:
                self._owner._note_stop(signal.symbol, self.portfolio.positions.get(signal.symbol, 0), blocked)
            return

        if not math.isfinite(signal.price) or signal.price <= 0:
            return
        pos = self.portfolio.positions.get(signal.symbol, 0)
        owner, risk = self._owner, self._owner.risk
        purpose = owner._purpose.get(signal.symbol, "unknown")
        if signal.side == "buy" and not (owner.event2 is not None and pos < 0) and not short_cover:
            why = risk.entry_block(signal.symbol, purpose, owner._plan_t0(signal.symbol))
            if why:
                owner._note_entry_block(signal.symbol, why)
                return
        if signal.side == "sell" and pos <= 0 and (signal.symbol in risk.exits or signal.symbol in risk.exited_at
                                                   or not risk.state_ok or signal.symbol in risk.uncertain):
            return                                   # no short entry in an exited/uncertain symbol
        e2 = self._owner.event2
        reducing_short = (e2 is not None or short_cover) and signal.side == "buy" and pos < 0

        if reducing_short:
            # Covering a short only reduces risk: never block it on cash/gross room.
            qty = min(signal.quantity, -int(pos))
        elif signal.side == "buy":
            # A hard limit checked at the FINAL outbound order boundary, not
            # just when generating a signal. Long-only and cash-funded.
            refs = self._owner._refs
            marks = {sym: (refs.get(sym) or self.market.mid_price(sym) or 0.0)
                     for sym, q in self.portfolio.positions.items() if q}
            # Unknown marks cannot be treated as zero risk.
            if any(px <= 0 for px in marks.values()):
                logging.warning("RISK UNKNOWN MARK: refusing new buy until positions priced")
                return
            gross = sum(abs(int(q)) * marks[sym]
                        for sym, q in self.portfolio.positions.items() if q)
            # Reserve risk for IOC orders already sent on OTHER symbols but
            # not yet filled or ACKed. Otherwise concurrent events can each
            # spend the same gross/cash budget.
            pending_buy = sum(
                max(0, f[1]) * (f[3] if len(f) > 3 else (refs.get(sym) or self.market.mid_price(sym) or 0.0))
                for sym, f in self._owner._inflight.items() if f[0] == "buy"
            )
            if any((refs.get(sym) or self.market.mid_price(sym) or 0) <= 0
                   for sym, f in self._owner._inflight.items() if f[0] == "buy"):
                return
            fee = max(float(self._owner.taker), BUY_FEE_BUFFER)
            available_cash = max(0.0, (self.portfolio.cash - (e2.cfg.cash_reserve if e2 else TRADER_CASH_RESERVE) * TRADER_STARTING_EQUITY - pending_buy * (1 + fee)) * 0.95)
            cap = e2.cfg.gross_cap if e2 else TRADER_GROSS_CAP
            if e2 is None and owner.active_room > 0:
                inventory = sum(risk.qty(sym, INITIAL) * marks.get(sym, 0.0) for sym in marks)
                cap = max(cap, inventory + owner.active_room * owner._room_mult(signal.symbol))
            gross_room = max(0.0, cap - gross - pending_buy)
            equity = self.portfolio.net_worth(self.market)
            if self._has_server_snapshot and (not equity or equity < TRADER_EQUITY_HALT):
                return
            qty = min(
                signal.quantity,
                max(0, (min(SEAT_POSITION_CAP, e2.cfg.cap_shares) if e2 else SEAT_POSITION_CAP) - pos),
                int(gross_room // max(signal.price, refs.get(signal.symbol, signal.price))) if signal.price > 0 else 0,
                int(available_cash // (signal.price * (1 + fee)))
                if signal.price > 0 else 0,
            )
        elif e2 is None and purpose == "short_entry" and owner.event_shorts and pos <= 0:
            # Event short (baseline extension): public gate, SSR, seat cap, equity floor, and the SAME gross cap /
            # active room as buys; stop-risk budget at the squeeze-stop distance.
            if not (owner._shorts_allowed and signal.symbol not in owner._ssr):
                return
            refs = owner._refs
            marks = {sym: (refs.get(sym) or self.market.mid_price(sym) or 0.0)
                     for sym, q in self.portfolio.positions.items() if q}
            if any(px <= 0 for px in marks.values()):
                return
            gross = sum(abs(int(q)) * marks[sym] for sym, q in self.portfolio.positions.items() if q)
            equity = self.portfolio.net_worth(self.market)
            if not equity or equity < TRADER_EQUITY_HALT:
                return
            cap = TRADER_GROSS_CAP
            if owner.active_room > 0:
                inventory = sum(risk.qty(sym, INITIAL) * marks.get(sym, 0.0) for sym in marks)
                cap = max(cap, inventory + owner.active_room)
            ref0 = refs.get(signal.symbol) or self.market.mid_price(signal.symbol) or signal.price
            sp = owner.shorts.get(signal.symbol) or {}
            d = max(0.005, SHORT_SQUEEZE * abs(sp.get("pct", 0.03)))
            room = risk.budget_room(refs, equity)
            qty = min(signal.quantity, max(0, SEAT_POSITION_CAP - abs(int(pos))),
                      int(max(0.0, cap - gross) // max(ref0, signal.price)),
                      int(room // max(1e-9, signal.price * d)))
        elif e2 is None or pos > 0:
            # Baseline sells existing long inventory only; Event2 exits longs the same way.
            qty = min(signal.quantity, max(0, pos))
        else:
            # Event2 short entry (pos <= 0): public gate, SSR, caps and equity floor at the boundary.
            owner = self._owner
            if not (e2.cfg.enable_short and owner._shorts_allowed and signal.symbol not in owner._ssr):
                return
            refs = owner._refs
            marks = {sym: (refs.get(sym) or self.market.mid_price(sym) or 0.0)
                     for sym, q in self.portfolio.positions.items() if q}
            if any(px <= 0 for px in marks.values()):
                return
            gross = sum(abs(int(q)) * marks[sym] for sym, q in self.portfolio.positions.items() if q)
            equity = self.portfolio.net_worth(self.market)
            if not equity or equity < TRADER_EQUITY_HALT:
                return
            ref0 = refs.get(signal.symbol) or self.market.mid_price(signal.symbol) or signal.price
            qty = min(signal.quantity,
                      max(0, min(SEAT_POSITION_CAP, e2.cfg.cap_shares) - abs(int(pos))),
                      int(max(0.0, e2.cfg.gross_cap - gross) // max(ref0, signal.price)))

        if signal.side == "buy" and not reducing_short and purpose in ("plan_entry", "event2", "react", "resume"):
            d = risk.cfg.policies[STRATEGY].distance(risk.sigma(signal.symbol)) or 0.015
            room = risk.budget_room(self._owner._refs, self.portfolio.net_worth(self.market) or 0.0)
            qty = min(qty, int(room // max(1e-9, signal.price * d)))
        if qty <= 0:
            if inventory_exit:
                self._owner._note_stop(signal.symbol, pos, "zero sellable quantity")
            return
        # Week 5 limits limit/IOC orders to +/-8% of the reference. Reject
        # our own stale or invalid prices before risking a venue PRICE_BAND.
        ref = self._owner._refs.get(signal.symbol) or self.market.mid_price(signal.symbol)
        if not ref or signal.price <= 0 or not 0.93 * ref <= signal.price <= 1.07 * ref:
            logging.info("RISK PRICE BAND skip %s %s @ %.2f ref=%.2f",
                         signal.symbol, signal.side, signal.price, ref or 0)
            if inventory_exit:
                self._owner._note_stop(signal.symbol, pos, "price outside 7% band of ref")
            return

        signal = signal.model_copy(update={"quantity": qty})
        maker = owner._exec_class(signal) == "maker" and not inventory_exit
        if maker:
            bid, ask = self.market.best_bid(signal.symbol), self.market.best_ask(signal.symbol)
            if not bid or not ask or ask <= bid:
                maker = False                         # no two-sided touch to rest against: IOC as before
            else:
                inside = ask - bid >= 0.02 - 1e-9     # room to improve the touch by one cent
                if signal.side == "buy":
                    px = min(round(bid + (0.01 if inside else 0.0), 2), signal.price)
                else:
                    px = max(round(ask - (0.01 if inside else 0.0), 2), signal.price)
                if not 0.93 * ref <= px <= 1.07 * ref:
                    maker = False
                else:
                    signal = signal.model_copy(update={"price": round(px, 2)})
        self._owner.on_sent(signal)
        if maker:
            p = owner.plans.get(signal.symbol)
            owner._maker[signal.symbol] = dict(oid=None, deadline=None, cancel=False, side=signal.side,
                                               state=p.state if p is not None else None)
        self._owner._inflight[signal.symbol].append(signal.price)
        if signal.symbol in self._owner._resume_pending:
            self._owner._resume_sent.add(signal.symbol)

        logging.info(
            "Order sent: %s %d %s @ %.2f (%s)",
            signal.side, qty, signal.symbol, signal.price, "LIMIT maker" if maker else "IOC",
        )

        await self._send(PlaceOrder(
            team_id=_config.TEAM_ID,
            symbol=signal.symbol,
            side=signal.side,
            order_type="limit" if maker else "ioc",
            price=signal.price,
            quantity=qty,
        ))

    async def _on_session_event(self, msg) -> None:
        """Auction gate, IPO/dividend bookkeeping, close-of-session reconcile."""
        d = msg.data or {}
        if msg.event == "MARKET_STATE":
            previously = set(self._owner._halted_symbols)
            market_was_halted = self._owner._market_halted
            # An incomplete or wrong-week replay must not silently lift a halt.
            current = type(d.get("week")) is int and d["week"] == self._owner._week
            halted = d.get("halted_symbols")
            if current and isinstance(halted, list) and all(isinstance(x, str) for x in halted):
                self._owner._halted_symbols = set(halted)
            if current and type(d.get("market_halted")) is bool:
                self._owner._market_halted = d["market_halted"]
            self._owner._resume_pending.update(previously - self._owner._halted_symbols)
            if market_was_halted and not self._owner._market_halted:
                self._owner._resume_pending.update(self._owner._refs)
        if msg.event == "SESSION_OPEN":
            # A reconnect does not necessarily replay WEEK_CHANGED.
            week = d.get("week", (d.get("scenario") or {}).get("week"))
            self._owner.on_session_open(d)
            if week is not None:
                logging.info("RISK SESSION WEEK %02d graded=%s shorts=%s",
                             int(week), self._owner._week5_active, self._owner._shorts_allowed)
        if msg.event in ("SESSION_CLOSED", "SESSION_PREOPEN"):
            self._between_sessions = True
        elif msg.event == "SESSION_OPEN":
            self._between_sessions = False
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
