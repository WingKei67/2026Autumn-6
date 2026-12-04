"""Week 10 trader — week 9's bot (week 8's multi-venue strategy behind the
team/risk.py layer), run like production software.

Three changes, nothing else in the strategy moves:

1. A faster decision path (scripts/profile_hot_path.py measures it).
   Week 7's `_decide` rescanned every symbol on every 0.1 s tick — three book
   lookups, three validity checks and an EWMA step per symbol — although a
   book changes about once a second; it copied the positions dict and re-ran
   the long-only audit every tick; and `strategy_pnl` rebuilt a set union of
   every symbol. Here:
     * incremental marks — `FastMarket` records which books changed; a tick
       re-reads only those (a full rescan when the market object is new);
     * the flash reference EWMA lives in preallocated numpy arrays and is
       stepped for every symbol at once with three in-place ufuncs (`out=`,
       `where=`) — no per-tick allocation, bit-identical to the scalar update;
     * the positions copy, the long-only audit and the P&L's "extra shares"
       list are rebuilt only when the positions actually change.
   The decisions are identical to week 9's (tests/test_trader_w10.py replays
   the same frames through both and compares every signal).

2. Observability. `team/decision_log.py` writes one JSON line per decision —
   signal, order (with its reason), risk block, fill, reject, lead-lag
   trigger, session event — plus a `state` line every second (P&L, positions,
   plans, flashes, quota, connectivity, risk state, latency percentiles), to
   sessions/decisions_<team>_<stamp>.jsonl. scripts/monitor.py follows it live
   or answers "what was the bot thinking at 14:32?" (`--at 14:32`).

3. The IPO lesson (ORCA Oct 23, LUNA Nov 20): both deals priced at the TOP of
   the range, oversubscribed 1.5x and 1.8x; our bottom-of-range bids
   (ORCA 100 @ $27, LUNA 10 @ $45) were allocated nothing, and LUNA listed
   +21 %. The indication now goes in at the top of the range, sized up for
   the pro-rata cut (IPO_EXPECTED_FILL), inside the same cash / cap / risk
   limits; W10_IPO_POLICY=w8 restores the old bid.

Run:  TEAM_ID=<seat id> PYTHONPATH=engine:. python -m team.trader_w10
      (every week-8 / week-9 knob still applies; STRUCTLOG=0 turns the log off)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import time
from collections import deque
from collections.abc import Mapping
from typing import Any

import numpy as np
from pydantic import ValidationError
from shared.messages import (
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

from team.decision_log import DecisionLog, DecisionLogHandler
from team.risk import PRIMARY, RiskLimits
from team.trader_w7 import (
    CASH_FLOOR,
    EVENT_GAP_SEC,
    EWMA_HALFLIFE_SEC,
    FLAT_AFTER_SEC,
    IPO_RISK_FRACTION,
    KILL_SWITCH,
    QUIET_DIP_BUYS,
    WIRE,
    _net_worth,
    _ok,
    code_version,
)
from team.trader_w8 import RefMarket
from team.trader_w9 import (  # first: w7 sets TICK_INTERVAL before trader.config loads
    RiskVenueClient,
    W9Bot,
    Week9Trader,
    discover_ports,
    venue_url,
)

logger = logging.getLogger("team.trader_w10")

LONG_ONLY_EVERY = 10          # ticks: the long-only audit's backstop when positions are unchanged
STATE_EVERY_S = 1.0           # a `state` line (and a log flush) this often
LAT_WINDOW = 600              # latency percentiles in the state line: the last this many samples
STALE_FEED_S = 5.0          # no primary frame for this long: the state line says the feed is down
SYM_CAPACITY = 32             # preallocated symbol slots (grown x2 if a session lists more)

# ── IPO (the Week 3 / ORCA and LUNA lesson) ─────────────────────────────────
IPO_POLICY = os.environ.get("W10_IPO_POLICY", "top")   # "top" | "w8" (bottom of range, 10 shares)
IPO_EXPECTED_FILL = 0.55      # ORCA 4000/5917 = 0.68, LUNA 3000/5302 = 0.57: plan for a 55 % fill
IPO_MAX_REQUEST = 1500        # shares, whatever the arithmetic says


# ── market data with a change set ───────────────────────────────────────────
class FastMarket(RefMarket):
    """RefMarket that also records which symbols' books changed since the
    strategy last looked (`dirty`), so a tick reads only those."""

    def __init__(self) -> None:
        super().__init__()
        self.dirty: set[str] = set()

    def update_book(self, snapshot: BookSnapshot) -> None:
        super().update_book(snapshot)
        self.dirty.add(snapshot.symbol)


class _EwmaView(Mapping):
    """Read-only dict view of the numpy EWMA, so week 7's `self._ewma.get(sym)`
    (the flash reference) keeps working."""

    def __init__(self, owner: Week10Trader) -> None:
        self._o = owner

    def __getitem__(self, sym: str) -> float:
        i = self._o._idx.get(sym)
        if i is None or not self._o._seen[i]:
            raise KeyError(sym)
        return float(self._o._ew[i])

    def __iter__(self):
        o = self._o
        return (s for s, i in o._idx.items() if o._seen[i])

    def __len__(self) -> int:
        return int(self._o._seen.sum())


# ── the strategy ────────────────────────────────────────────────────────────
class Week10Trader(Week9Trader):
    """Week 9's decisions on an incremental, allocation-free hot path, with a
    structured decision log and the top-of-range IPO indication."""

    def __init__(self, limits: RiskLimits | None = None) -> None:
        super().__init__(limits)
        self._alpha = 1.0 - 0.5 ** (config.TICK_INTERVAL_SEC / EWMA_HALFLIFE_SEC)
        self._idx: dict[str, int] = {}
        self._alloc(SYM_CAPACITY)
        self._ewma = _EwmaView(self)                   # replaces week 7's dict
        self._mkt: Any = None                          # the market object the marks came from
        self._lo_n = -LONG_ONLY_EVERY
        self._pnl_pos: dict[str, int] | None = None
        self._pnl_base: dict[str, int] | None = None
        self._extra: list[tuple[str, int]] = []
        self.why = ""                                  # what produced the last signal
        self.dlog = DecisionLog(None)                  # W10Bot.run() opens the real one
        self._wrap_risk_check()

    # ── preallocated state ───────────────────────────────────────────────
    def _alloc(self, n: int) -> None:
        old = getattr(self, "_m", None)
        m, ew = np.zeros(n), np.zeros(n)
        valid, seen = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
        if old is not None:
            k = len(old)
            m[:k], ew[:k], valid[:k], seen[:k] = self._m, self._ew, self._valid, self._seen
        self._m, self._ew, self._valid, self._seen = m, ew, valid, seen
        self._tmp = np.zeros(n)

    def _slot(self, sym: str) -> int:
        i = self._idx.get(sym)
        if i is None:
            i = len(self._idx)
            if i >= len(self._m):
                self._alloc(2 * len(self._m))
            self._idx[sym] = i
        return i

    # ── marks: O(changed books) + one vector step ────────────────────────
    def _refresh_marks(self, market) -> None:
        dirty = getattr(market, "dirty", None)
        if dirty is None or market is not self._mkt:
            self._mkt = market                         # new market (reconnect) or a plain MarketData
            syms = market.symbols()
            if dirty is not None:
                dirty.clear()
            if dirty is None:
                self._mkt = None                       # nothing tracks changes: rescan every tick
        elif dirty:
            syms = list(dirty)
            dirty.clear()
        else:
            syms = ()
        for sym in syms:
            i = self._slot(sym)
            mid = market.mid_price(sym)
            if _ok(mid) and _ok(market.best_bid(sym)) and _ok(market.best_ask(sym)):
                self._mids[sym] = mid
                self._m[i] = mid
                self._valid[i] = True
                if not self._seen[i]:                  # week 7: the first value is the mid itself
                    self._ew[i] = mid
                    self._seen[i] = True
            else:
                self._valid[i] = False                 # week 7 skips a one-sided book's step
        # ew += a * (m - ew) on every two-sided book, in place
        np.subtract(self._m, self._ew, out=self._tmp)
        np.multiply(self._tmp, self._alpha, out=self._tmp)
        np.add(self._ew, self._tmp, out=self._ew, where=self._valid)

    # ── P&L: the extra-shares list is rebuilt only when positions change;
    #    an unlisted IPO allocation is marked at its offer (a fix, see below) ─
    def strategy_pnl(self, portfolio) -> float:
        pos = portfolio.positions
        if self._pnl_pos is None or pos != self._pnl_pos or self._base is not self._pnl_base:
            self._pnl_pos, self._pnl_base = dict(pos), self._base
            self._extra = [(s, e) for s in set(pos) | set(self._base)
                           if (e := int(pos.get(s, 0)) - self._base.get(s, 0))]
        pnl = portfolio.cash - (self._start_cash or 0.0)
        mids, offer = self._mids, self._ipo_px
        for s, e in self._extra:
            m = mids.get(s)
            if m is None:
                # Week 7 skipped a symbol with no two-sided book yet. An IPO allocation
                # has none until it lists, so its cash outlay read as a loss: the local
                # week-8 run (Dec 4) got 200 LUNA @ $45 and the strategy kill switch
                # tripped at -$8,910. Mark it at the offer, as mark() does.
                m = offer.get(s)
            if m is not None:
                pnl += e * m
        return pnl

    # ── the decision: week 7's _decide, same branches, same order ────────
    def _decide(self, market, portfolio):
        self._n += 1
        self._refresh_marks(market)
        if not self.books_ready:
            return None                               # positions / cash not known yet: no orders
        pos = portfolio.positions
        changed = pos != self._last_pos
        if changed or self._n - self._lo_n >= LONG_ONLY_EVERY:
            self._lo_n = self._n
            self._check_long_only(portfolio)          # an alert only: it never changes an order
        nw = _net_worth(portfolio, market)
        self._last_cash, self._last_nw = portfolio.cash, nw
        if changed:
            self._last_pos = dict(pos)
        if self._start_cash is None:
            self._start_cash = portfolio.cash
            self._start_nw = nw
            self._base = {s: int(q) for s, q in pos.items() if q}

        pnl = self.strategy_pnl(portfolio)
        self._peak_pnl = max(self._peak_pnl, pnl)
        halted = pnl < self._peak_pnl - KILL_SWITCH * self._start_nw
        if halted != self.halted:
            self.halted = halted
            logger.warning("KILL SWITCH %s: strategy P&L %+.2f (peak %+.2f)",
                           "ON" if halted else "off", pnl, self._peak_pnl)

        if not self.send_ok():
            return None

        sig = self._flash_step(market, portfolio, nw)
        if sig is not None:
            self.why = "flash fade" if self._flash.get(sig.symbol, {}).get("state") == "enter" \
                else "flash exit"
            return sig

        best = None
        if self.plans:
            for sym, p in list(self.plans.items()):
                if not self.tradeable(sym):
                    p.t0 += config.TICK_INTERVAL_SEC
                    continue
                sig, urgency = self._step(p, market, portfolio, nw, halted or self.margin_called)
                if p.state == "done":
                    self.plans.pop(sym, None)
                if sig is not None and (
                        self.now() - self._last_order.get(sig.symbol, -1e9) < EVENT_GAP_SEC):
                    sig = None
                if sig is not None and (best is None or urgency > best[0]):
                    best = (urgency, sig, p)
        if best:
            _, sig, p = best
            if p.state == "derisk":
                p.core_sent += sig.quantity
            self._last_order[sig.symbol] = self.now()
            self.why = f"event plan {p.mode}/{p.state}"
            return sig

        sig = self._quiet(market, portfolio)
        if sig is not None:
            self.why = "quiet"
        return sig

    def _quiet_idle(self, portfolio) -> bool:
        """True when week 7/8's `_quiet` can only return None: no position we
        opened (`_entry`) or were allocated (`_ipo_live`), no short to cover,
        no probe, the heartbeat already sent, FLAT_CORE and dip buys off.
        `_quiet` would otherwise call `_ready()` and `tradeable()` for every
        granted holding each tick, only to skip it at `sym not in _entry`."""
        if (not self._heartbeat_sent or self._probe or self._ipo_live or self._covering
                or QUIET_DIP_BUYS or (self.FLAT_CORE and self.now() >= FLAT_AFTER_SEC)):
            return False
        pos = portfolio.positions
        if pos and min(pos.values()) < 0:
            return False
        return not any(pos.get(s, 0) > 0 for s in self._entry)

    def _quiet(self, market, portfolio):
        if self._quiet_idle(portfolio):
            return None
        return super()._quiet(market, portfolio)

    def on_tick(self, market, portfolio):
        sig = super().on_tick(market, portfolio)       # week 7's timed wrapper -> _decide above
        if sig is not None and self.dlog.enabled:
            self.dlog.write("signal", symbol=sig.symbol, side=sig.side, qty=int(sig.quantity),
                            price=sig.price, why=self.why)
        return sig

    # ── risk decisions into the log ──────────────────────────────────────
    def _wrap_risk_check(self) -> None:
        check = self.risk.check

        def logged_check(venue, symbol, side, qty, price, positions, **kw):
            d = check(venue, symbol, side, qty, price, positions, **kw)
            if d.qty < qty:
                self.dlog.write("block", venue=venue, symbol=symbol, side=side, qty=int(qty),
                                allowed=int(d.qty), reason=d.reason,
                                purpose=kw.get("purpose", "strategy"))
            return d

        self.risk.check = logged_check

    # ── the IPO: top of the range, sized for the pro-rata cut ────────────
    def on_ipo(self, symbol, lo, hi, shares, data):
        if IPO_POLICY != "top":
            return super().on_ipo(symbol, lo, hi, shares, data)
        if not symbol or not (hi > 0) or hi < lo:
            return None
        self._ipo_symbols.add(symbol)
        px = round(float(hi), 2)
        cap_room = min(self.position_cap() - max(0, int(self._last_pos.get(symbol, 0))),
                       self.room(px))
        if self._last_nw and self._last_cash is not None:
            want = int(IPO_RISK_FRACTION * self._last_nw / px)        # the allocation we want
            by_cash = int(max(0.0, self._last_cash - CASH_FLOOR) / px)
        else:
            want = by_cash = 100
        # Ask for want / fill so the pro-rata cut leaves about `want`; never more than
        # a full fill could hold: the caps, the cash (the venue rejects an unbacked
        # indication) and the deal.
        request = min(math.ceil(want / IPO_EXPECTED_FILL), IPO_MAX_REQUEST, cap_room, by_cash,
                      int(shares) if shares else IPO_MAX_REQUEST)
        if request <= 0:
            logger.warning("IPO %s: no room for an indication (cap %d, cash %d)", symbol,
                           cap_room, by_cash)
            return None
        d = self.risk.check(PRIMARY, symbol, "buy", int(request), px,
                            {PRIMARY: dict(self._last_pos)}, purpose="ipo")
        if not d.ok:
            logger.warning("IPO %s: no indication (%s)", symbol, d.reason)
            return None
        logger.info("IPO bid (w10) %s qty=%d max=%.2f — top of %.2f-%.2f; want %d after a %.0f%% "
                    "pro-rata fill (ORCA/LUNA both priced at the top, 1.5-1.8x covered)",
                    symbol, d.qty, px, lo, hi, want, 100 * IPO_EXPECTED_FILL)
        self.dlog.write("ipo", symbol=symbol, qty=int(d.qty), max_price=px, lo=lo, hi=hi,
                        offered=shares, want=want, expected_fill=IPO_EXPECTED_FILL)
        return d.qty, px


# ── a secondary venue, logged ───────────────────────────────────────────────
class LoggedVenueClient(RiskVenueClient):
    """Week 9's risk-gated venue client; its orders, fills and rejects also go
    to the decision log."""

    @property
    def dlog(self) -> DecisionLog:
        return self.bot._owner.dlog

    async def send_ioc(self, sym, side, qty, px, why, purpose: str = "strategy") -> bool:
        ok = await super().send_ioc(sym, side, qty, px, why, purpose)
        if ok:
            self.dlog.write("order", venue=self.name, symbol=sym, side=side, qty=int(qty),
                            price=round(px, 2), type="ioc", why=why, purpose=purpose)
        return ok

    def _on_fill(self, msg: TradeExecution) -> None:
        super()._on_fill(msg)
        me = config.TEAM_ID
        if me in (msg.buyer_id, msg.seller_id):
            self.dlog.write("fill", venue=self.name, symbol=msg.symbol,
                            side="buy" if msg.buyer_id == me else "sell", qty=int(msg.quantity),
                            price=msg.price, fee=msg.fee if msg.taker_id == me else -msg.maker_rebate,
                            pos=self.positions.get(msg.symbol, 0),
                            session_pnl=round(self.bot.risk.session_pnl(), 2))

    def _on_reject(self, msg: ErrorMsg) -> None:
        super()._on_reject(msg)
        self.dlog.write("reject", venue=self.name, code=msg.code, msg=msg.message,
                        symbol=self._last_symbol)


# ── the plumbing ────────────────────────────────────────────────────────────
class W10Bot(W9Bot):
    def __init__(self, owner: Week10Trader, venue_urls: list[str] | None = None,
                 links=None) -> None:
        super().__init__(owner, venue_urls, links)
        self.market = FastMarket()
        self.venues = [LoggedVenueClient(v.url, self) for v in self.venues]
        self._lat_ingest: deque[float] = deque(maxlen=5000)    # per book frame, us
        self._order_why = ""
        self._wrap_detector()

    @property
    def dlog(self) -> DecisionLog:
        return self._owner.dlog

    # ── one frame: week 7's dispatch, timed ──────────────────────────────
    async def handle_frame(self, raw: str | bytes) -> None:
        """Parse and dispatch one exchange frame (W7Bot.listen's body)."""
        t0 = time.perf_counter()
        try:
            msg = WIRE.validate_json(raw)
        except ValidationError as exc:
            if exc.errors()[0]["type"] != "union_tag_invalid":
                logger.warning("Malformed frame dropped: %s", exc.errors()[0].get("msg"))
                return
            if self.tape:
                self.tape.frame(raw)
            return
        if self.tape:
            self.tape.frame(raw)
        if isinstance(msg, BookSnapshot):
            self.market.update_book(msg)
            self._lat_ingest.append((time.perf_counter() - t0) * 1e6)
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

    async def listen(self) -> None:
        self.risk.on_connect(PRIMARY)
        try:
            async for raw in self._ws:
                self._last_frame = time.monotonic()
                self._quiet_alerted = False
                await self.handle_frame(raw)
        finally:
            self.risk.on_disconnect(PRIMARY)

    # ── what goes on the wire ────────────────────────────────────────────
    async def _send(self, msg) -> None:
        await super()._send(msg)
        if isinstance(msg, PlaceOrder):
            self.dlog.write("order", venue=PRIMARY, symbol=msg.symbol, side=msg.side,
                            qty=int(msg.quantity), price=msg.price, type=msg.order_type,
                            why=self._order_why or self._owner.why)
            self._order_why = ""
        elif isinstance(msg, IPOSubscribe):
            self.dlog.write("order", venue=PRIMARY, symbol=msg.symbol, side="buy",
                            qty=int(msg.quantity), price=msg.max_price, type="ipo_subscribe",
                            why="IPO indication")

    async def _send_primary_ioc(self, sym, side, qty, px, why, purpose: str = "strategy") -> bool:
        self._order_why = why
        try:
            return await super()._send_primary_ioc(sym, side, qty, px, why, purpose)
        finally:
            self._order_why = ""

    # ── what comes back ──────────────────────────────────────────────────
    def _on_trade(self, msg: TradeExecution) -> None:
        super()._on_trade(msg)
        me = config.TEAM_ID
        if me in (msg.buyer_id, msg.seller_id) and self.dlog.enabled:
            o = self._owner
            self.dlog.write("fill", venue=PRIMARY, symbol=msg.symbol,
                            side="buy" if msg.buyer_id == me else "sell", qty=int(msg.quantity),
                            price=msg.price,
                            fee=(msg.fee if msg.taker_id == me
                                 else -msg.maker_rebate if msg.maker_id == me else 0.0),
                            pos=int(self.portfolio.positions.get(msg.symbol, 0)),
                            strategy_pnl=(round(o.strategy_pnl(self.portfolio), 2)
                                          if o._start_cash is not None else None),
                            session_pnl=round(self.risk.session_pnl(), 2))

    def _on_reject(self, msg: ErrorMsg) -> None:
        super()._on_reject(msg)
        self.dlog.write("reject", venue=PRIMARY, code=msg.code, msg=msg.message,
                        symbol=self._last_symbol)

    async def _on_session_event(self, msg: SessionEvent) -> None:
        d = {k: v for k, v in (msg.data or {}).items() if k != "scenario"}
        self.dlog.write("event", event=msg.event, msg=msg.message, data=d)
        await super()._on_session_event(msg)

    # ── lead-lag triggers ────────────────────────────────────────────────
    def _wrap_detector(self) -> None:
        update = self.detector.update

        def logged_update(sym, ref, now):
            hits = update(sym, ref, now)
            if hits:                                   # rare: only then snapshot the counters
                st = self.stats
                self._hits = hits
                self._before = (st["muted"], st["cooldown"], len(self._link_q))
            return hits

        self._hits: list | None = None
        self._before = (0, 0, 0)
        self.detector.update = logged_update

    def _on_primary_snapshot(self, snap: BookSnapshot) -> None:
        super()._on_primary_snapshot(snap)
        if self._hits is not None:
            hits, self._hits = self._hits, None
            if not self.dlog.enabled:
                return
            st, before = self.stats, self._before
            muted, cool, queued = (st["muted"] - before[0], st["cooldown"] - before[1],
                                   len(self._link_q) - before[2])
            for ln, r in hits:
                self.dlog.write("link", leader=ln.leader, follower=ln.follower, lag=ln.lag,
                                sign=ln.sign, r_bp=round(1e4 * r, 2),
                                outcome=("queued" if queued > 0 else "muted" if muted
                                         else "cooldown" if cool else "warmup/closed"))

    # ── health: one state line a second ──────────────────────────────────
    def state(self) -> dict[str, Any]:
        o, r, now = self._owner, self.risk, time.monotonic()
        pos = {s: int(q) for s, q in self.portfolio.positions.items() if q}
        tick = sorted(list(o._lat)[-LAT_WINDOW:])
        ing = sorted(list(self._lat_ingest)[-LAT_WINDOW:])
        q = (lambda xs, f: round(xs[min(int(f * len(xs)), len(xs) - 1)], 1) if xs else None)
        age = now - self._last_frame                   # a dead socket object can linger: trust the feed
        conn = {PRIMARY: {"up": self._ws is not None and age < STALE_FEED_S,
                          "last_frame_s": round(age, 2), "connects": self.connects}}
        for v in self.venues:
            conn[v.name] = {"up": v.connected, "sent": v.n_sent, "fills": v.fills,
                            "rejects": v.rejects, "quota_rejects": v.quota_rejects,
                            "net": {s: n for s, n in v.link_net.items() if n}}
        return {
            "session_open": self._session_open, "auction": self.auction,
            "books_ready": o.books_ready, "cash": round(self.portfolio.cash, 2),
            "nw": round(o._last_nw, 2) if o._last_nw else None,
            "strategy_pnl": round(o.strategy_pnl(self.portfolio), 2) if o._start_cash is not None else None,
            "peak_pnl": round(o._peak_pnl, 2), "kill_switch": o.halted,
            "positions": pos,
            "plans": {s: f"{p.mode}/{p.state}" for s, p in o.plans.items()},
            "flashes": {s: f["state"] for s, f in o._flash.items() if f["state"] != "done"},
            "halted": sorted(s for s in o._mids if not o.tradeable(s)),
            "quota": {"tokens": round(self._tokens, 2), "rate": self._rate, "sent": self.n_sent,
                      "quota_rejects": self.quota_rejects, "rejects": self.rejects,
                      "throttled": self.throttled},
            "conn": conn,
            "risk": {"killed": r.killed, "reason": r.kill_reason, "reduce_only": r.reduce_only,
                     "sym_reduce": sorted(r.sym_reduce), "session_pnl": round(r.session_pnl(), 2),
                     "blocked": dict(r.n_blocked)},
            "links": {k: v for k, v in self.stats.items() if not isinstance(v, dict)},
            "lat_us": {"tick_p50": q(tick, .5), "tick_p99": q(tick, .99),
                       "ingest_p50": q(ing, .5), "ingest_p99": q(ing, .99), "n": len(tick)},
            "mids": {s: round(m, 4) for s, m in o._mids.items()},
        }

    async def _state_task(self) -> None:
        while True:
            await asyncio.sleep(STATE_EVERY_S)
            try:
                self.dlog.write("state", **self.state())
                self.dlog.flush()
            except Exception:
                logger.exception("STATE line failed")

    async def run(self) -> None:
        o = self._owner
        o.dlog = DecisionLog.open_default(config.TEAM_ID, tick=lambda: o._n)
        handler = DecisionLogHandler(o.dlog)
        logging.getLogger("team").addHandler(handler)
        if o.dlog.enabled:
            logger.info("DECISION LOG %s", o.dlog.path)
        lim = self.risk.limits
        o.dlog.write("start", code=code_version(), team=config.TEAM_ID, exchange=config.EXCHANGE_URL,
                     venues=[v.url for v in self.venues],
                     links=[f"{ln.label()} lag {ln.lag} sign {ln.sign:+d} k {ln.k}" for ln in self.links],
                     limits={k: getattr(lim, k) for k in vars(lim)}, ipo_policy=IPO_POLICY)
        o.dlog.flush()
        task = asyncio.create_task(self._state_task())
        try:
            await super().run()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            logging.getLogger("team").removeHandler(handler)
            o.dlog.close()


def _run(trader: Week10Trader) -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    raw = os.environ.get("W8_VENUES", "").strip()
    primary = config.EXCHANGE_URL
    ports = [p for p in raw.split(",") if p.strip()] if raw else discover_ports(primary)
    urls = [venue_url(p, primary) for p in ports]
    urls = [u for u in urls if u.rstrip("/") != primary.rstrip("/")]
    asyncio.run(W10Bot(trader, urls).run())


if __name__ == "__main__":
    try:
        _run(Week10Trader())
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")
