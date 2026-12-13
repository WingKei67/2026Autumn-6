"""Finale trader (Phase 5 Part A) — Week 10's production bot plus the three finale skills in team/finale_wk.py.

What it adds to team/trader_w10.py, and nothing else:

  * house-desk tells: every public print (the venue broadcasts each trade with buyer_id / seller_id) is fed
    to DeskTellTracker, on the primary and on every secondary venue; a closed small desk order is a tell, the
    size rule turns it into a direction, and the bot sends a 1-share IOC on THAT venue within
    FINALE_DESK_DEADLINE_S. On a venue whose taker fee is <= FINALE_DESK_TAKE_MAX_BP (15) the IOC crosses (a real
    1-share trade); elsewhere it is a "touch" IOC at our own side of our last snapshot (a buy at the bid, a sell
    at the ask). A touch IOC normally takes nothing, but it is matched against the LIVE book, so after a fast move
    it can fill as a taker; the risk gate therefore treats every finale order as risk-increasing (limits,
    reduce-only, kill switch). The edge is ~13 bp against a ~16 bp spread (research/phase5/results/desk_tells.json).
  * the NEWS tape: session_event NEWS -> NewsModel -> an IOC on the headline's symbol on the venue that
    printed the headline (the tape differs per venue). It crosses the spread ("take") only where that venue's
    taker fee is <= FINALE_NEWS_TAKE_MAX_BP, otherwise it sends the touch IOC. A news position is closed
    after FINALE_NEWS_HOLD_S (the move lands within about a minute).
  * ARENA-10 futures: FLAT. FinaleRiskManager refuses any order that would open or grow a futures position,
    on every path (strategy, desk, news, IPO); only reducing an existing futures position passes.
  * the finale preset: the week-8 scenario features that are not part of the finale are OFF by default —
    lead-lag links (FINALE_LINKS=1 to keep them), calendar event trades (FINALE_EVENTS=1), IPO bids (FINALE_IPO=1)
    and Week 7's
    base strategy (FINALE_BASE=1) — so no other order lands in a tell's or a headline's scoring window.

Every order still goes through team/risk.py (limits, stops, kill switch, halts, reject storms) and into the
decision log (kind "finale" lines: tell, headline, decision, why, venue, latency).

Provenance (renamed 2026-12-11 to follow the team's one-file-per-owner convention; owner: Yao Zhao, seat
6_rings_trader_1). During the live finale on Sun Dec 6 this module was team/trader_finale.py (team/finale.py for the
logic). Three versions ran on 6_rings_trader_1: 61593a3 (tag finale-2026-12-06, 11:23:43-12:25:13; auto-killed 12:12:42
by the reject-rate check), 3c1927e (12:25:37-12:47:13: venue-anchored LULD collar, PRICE_BAND suppression, risk-book
restore) and 76628a6 (12:47:14 to the close: venue-own marks for one-sided books). This file is 76628a6's code; its
logic is unchanged by the rename. team/trader_finale.py on develop is a DIFFERENT bot (Yiran Shao's, trader_3).

Run:  TEAM_ID=<seat id> PYTHONPATH=engine:. python -m team.trader_finale_wk
Kill: touch sessions/KILL_<team id>   (write "flatten" in it to also flatten)   or   kill -USR1 <pid>
"""
from __future__ import annotations

import os
import asyncio  # noqa: E402
import contextlib  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import math  # noqa: E402
import re  # noqa: E402
import time  # noqa: E402

from pydantic import ValidationError  # noqa: E402

from team.trader_w10 import (  # noqa: E402  (imports trader_w9 / w7 first, as the week-10 module requires)
    PRIMARY,
    LoggedVenueClient,
    RiskLimits,
    W10Bot,
    Week10Trader,
)
from shared.messages import (  # noqa: E402
    BookSnapshot,
    ErrorMsg,
    Leaderboard,
    OrderAck,
    PlaceOrder,
    PortfolioUpdate,
    SessionEvent,
    TradeExecution,
)
from trader import config  # noqa: E402

from team.finale_wk import (  # noqa: E402
    Action,
    DeskTellModel,
    FinaleBrain,
    FinaleConfig,
    NewsModel,
    is_future,
)
import team.trader_w7 as _w7  # noqa: E402
import team.trader_w8 as _w8  # noqa: E402
from team.risk import RiskManager  # noqa: E402
from team.trader_w7 import WIRE, code_version  # noqa: E402
from team.trader_w8 import LinkDetector  # noqa: E402
from team.trader_w9 import discover_ports, venue_url  # noqa: E402

logger = logging.getLogger("team.trader_finale_wk")

FINALE_LOOP_S = float(os.environ.get("FINALE_LOOP_S", "0.05"))
BOOK_STALE_S = float(os.environ.get("FINALE_BOOK_STALE_S", "10"))
BASE_STRATEGY = os.environ.get("FINALE_BASE", "0") == "1"
KEEP_LINKS = os.environ.get("FINALE_LINKS", "0") == "1"
IPO_ON = os.environ.get("FINALE_IPO", "0") == "1"
EVENTS_ON = os.environ.get("FINALE_EVENTS", "0") == "1"   # week 8's calendar-event trades      # week 10 bids the top of an IPO range (up to 1,500 sh)
# Message budgets. Week 7 split the team's venue quota over five seats (1 msg/s, burst 2); the finale runs ONE
# seat per team, and a tell is worth an order within ~1.5 s, so the finale seat gets a larger bucket. The
# venue's own quota rejects still halve the rate (W7Bot / VenueClient), and quota rejects never trip the kill.
FINALE_ORDER_RATE = float(os.environ.get("FINALE_ORDER_RATE", "3.0"))
FINALE_ORDER_BURST = float(os.environ.get("FINALE_ORDER_BURST", "4.0"))
_w7.ORDER_BURST = max(_w7.ORDER_BURST, FINALE_ORDER_BURST)
_w8.VENUE_BURST = max(_w8.VENUE_BURST, FINALE_ORDER_BURST)


# ── ARENA-10: flat, enforced in the risk gate ───────────────────────────────
class FinaleRiskManager(RiskManager):
    """team/risk.py plus the futures flat policy: an order that would open or grow a futures position is
    refused; reducing an existing one (toward flat, never through it) is allowed."""

    VENUE_REF_MAX_AGE_S = 5.0    # a secondary-venue order needs that venue's own mark, at most this old
    PRICE_BAND_BLOCK_S = 60.0    # after a venue PRICE_BAND reject, no order on that venue/symbol for this long

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.asset_types: dict[str, str] = {}
        self.venue_ref_t: dict[tuple[str, str], float] = {}

    def set_venue_ref(self, venue: str, symbol: str, ref) -> None:
        """A secondary venue's own mark (BookSnapshot.ref_price): that venue's exchange LULD band is centred
        on it, so our collar for that venue is too. Missing / zero / non-finite values are ignored."""
        if ref is not None and math.isfinite(ref) and ref > 0:
            self.refs[(venue, symbol)] = float(ref)
            self.venue_ref_t[(venue, symbol)] = self.clock()

    def _mark(self, venue: str, symbol: str) -> float | None:
        """Valuation for session P&L and position stops. RiskManager._mark falls back to the SEAT mark (the
        primary's mid) when a venue's book is one-sided; the secondaries trade at other price levels (Dec 6:
        META 493 vs 584, AMZN 182 vs 210), so a one-sided secondary book produced phantom losses and false
        position stops. On a secondary: its two-sided mid, else ITS OWN last mark (ref_price, finite and
        > 0, set only from that venue's snapshots), and the seat mark only if the venue never sent one."""
        if venue != PRIMARY:
            q = self.quotes.get((venue, symbol))
            two_sided = q is not None and q[0] is not None and q[1] is not None and 0 < q[0] < q[1]
            ref = self.refs.get((venue, symbol))
            if not two_sided and ref is not None and (venue, symbol) in self.venue_ref_t:
                return ref
        return super()._mark(venue, symbol)

    def on_reject(self, venue: str, code: str, message: str = "", symbol: str | None = None) -> None:
        if code == "PRICE_BAND":                        # "<SYM> <side> at <px> is outside the LULD band ..."
            m = re.match(r"([A-Z][A-Z0-9.\-]*) (?:buy|sell) at ", message or "")
            symbol = m.group(1) if m else symbol        # the reject names its symbol; our last order may not
        super().on_reject(venue, code, message, symbol)
        if code == "PRICE_BAND" and symbol:
            until = self.clock() + self.PRICE_BAND_BLOCK_S
            if until > self.blocked_until.get((venue, symbol), float("-inf")):
                self.blocked_until[(venue, symbol)] = until
            logger.warning("RISK %s %s PRICE_BAND reject: no orders there for %.0fs", venue, symbol,
                           self.PRICE_BAND_BLOCK_S)

    def check(self, venue, symbol, side, qty, price, positions, *, bid=None, ask=None, purpose="strategy"):
        # The manual kill file is honoured AT the send boundary (the Phase 3 repair), not only on the next
        # risk tick: one stat() per order.
        if self.kill_file is not None and not self.killed and self.kill_file.exists():
            self._kill_file_t = float("-inf")
            self._poll_files(self.clock())
        if venue != PRIMARY and self.clock() - self.venue_ref_t.get((venue, symbol), float("-inf")) \
                > self.VENUE_REF_MAX_AGE_S:
            return self._block(venue, symbol, "no fresh venue reference")
        if is_future(symbol, self.asset_types):
            pos = int((positions.get(venue) or {}).get(symbol, 0))
            reducing = (side == "sell" and pos > 0) or (side == "buy" and pos < 0)
            if not reducing:
                return self._block(venue, symbol, "futures flat policy")
            qty = min(int(qty), abs(pos))
        # Every finale order, touch or take, is a risk-increasing order for the gate: a touch IOC is priced on our
        # last snapshot but matched against the live book, so it CAN fill (a stale quote, a fast market). No
        # exception to reduce-only, limits or the kill switch.
        return super().check(venue, symbol, side, qty, price, positions, bid=bid, ask=ask, purpose=purpose)


def restore_risk_books(risk: RiskManager, spec: str, team: str) -> int:
    """FINALE_RESTORE_TAPES="primary=<tape>,feed-8773=<tape>,...": replay OUR fills from a stopped process's
    tapes into the risk layer's books, in time order and with the fee rule the live fill handlers use, so the
    session P&L, the position stops and the flatten scope continue across a restart. Returns the fill count."""
    fills = []
    for part in [p for p in spec.split(",") if p.strip()]:
        venue, path = (x.strip() for x in part.split("=", 1))
        with open(path) as fh:
            for line in fh:
                if "trade_execution" not in line or team not in line:
                    continue
                r = json.loads(line)
                m = r["msg"] if isinstance(r["msg"], dict) else json.loads(r["msg"])
                if m.get("type") != "trade_execution" or team not in (m.get("buyer_id"), m.get("seller_id")):
                    continue
                side = "buy" if m["buyer_id"] == team else "sell"
                if m.get("taker_id") == team:
                    fee = float(m.get("fee") or 0.0)
                elif venue != PRIMARY or m.get("maker_id") == team:
                    fee = -float(m.get("maker_rebate") or 0.0)
                else:
                    fee = 0.0
                fills.append((float(r["ts"]), venue, m["symbol"], side, int(m["quantity"]), float(m["price"]), fee))
    fills.sort(key=lambda f: f[0])
    for _, venue, sym, side, qty, px, fee in fills:
        risk.on_fill(venue, sym, side, qty, px, fee)
    return len(fills)


# ── the strategy object ─────────────────────────────────────────────────────
class FinaleTrader(Week10Trader):
    def __init__(self, limits: RiskLimits | None = None, cfg: FinaleConfig | None = None,
                 desk: DeskTellModel | None = None, news: NewsModel | None = None) -> None:
        super().__init__(limits)
        old = self.risk
        self.risk = FinaleRiskManager(old.limits, team_id=old.team_id, kill_file=old.kill_file,
                                      reset_file=old.reset_file, clock=old.clock)
        self._wrap_risk_check()                    # week 10's block logging, on the new gate
        spec = os.environ.get("FINALE_RESTORE_TAPES", "").strip()
        if spec:
            n = restore_risk_books(self.risk, spec, config.TEAM_ID)
            logger.warning("RISK RESTORED %d fills from a stopped process: open %s", n,
                           {f"{v}:{s}": b.pos for (v, s), b in self.risk.books.items() if b.pos})
        self.cfg = cfg or FinaleConfig.from_env(os.environ)
        self.brain = FinaleBrain(self.cfg, desk or DeskTellModel.load(), news or NewsModel.load(),
                                 self.risk.asset_types)

    def on_ipo(self, symbol, lo, hi, shares, data):
        """No IPO indication in the finale preset: it is not a Part A bar, and week 10's top-of-range bid can
        allocate a large block. FINALE_IPO=1 restores week 10's bid (inside the same risk checks)."""
        if not IPO_ON:
            logger.info("IPO %s: finale preset, no indication (FINALE_IPO=1 to bid)", symbol)
            return None
        return super().on_ipo(symbol, lo, hi, shares, data)

    def _decide(self, market, portfolio):
        if BASE_STRATEGY:
            return super()._decide(market, portfolio)
        self._n += 1                               # keep the logical clock and the marks current
        self._refresh_marks(market)
        return None


# ── a secondary venue: also feeds desk prints and headlines ─────────────────
class FinaleVenueClient(LoggedVenueClient):
    def __init__(self, url, bot) -> None:
        super().__init__(url, bot)
        self.book_t: dict[str, float] = {}
        self._rate = max(self._rate, FINALE_ORDER_RATE)

    async def listen(self) -> None:
        """VenueClient.listen (risk-gated by RiskVenueClient.listen's connect/disconnect hooks), plus the finale
        feeds: other teams' prints go to the desk tracker, NEWS goes to the brain."""
        self.bot.risk.on_connect(self.name)
        me = config.TEAM_ID
        brain = self.bot._owner.brain
        try:
            async for raw in self.ws:
                try:
                    msg = WIRE.validate_json(raw)
                except ValidationError:
                    continue
                if self.tape:
                    self.tape.frame(raw)
                if isinstance(msg, BookSnapshot):
                    bid = msg.bids[0][0] if msg.bids else None
                    ask = msg.asks[0][0] if msg.asks else None
                    self.bot.risk.set_venue_ref(self.name, msg.symbol, msg.ref_price)   # anchors this venue's collar
                    self.books[msg.symbol] = (bid, ask)
                    self.book_t[msg.symbol] = time.monotonic()
                    if msg.asset_type != "equity":
                        self.bot.risk.asset_types[msg.symbol] = msg.asset_type
                elif isinstance(msg, TradeExecution):
                    if me in (msg.buyer_id, msg.seller_id):
                        self._on_fill(msg)
                    else:
                        brain.on_print(self.name, msg.symbol, msg.buyer_id, msg.seller_id, msg.quantity)
                elif isinstance(msg, PortfolioUpdate):
                    if msg.team_id == me:
                        self.positions = {s: int(q) for s, q in msg.positions.items() if q}
                        self.cash = msg.cash
                elif isinstance(msg, Leaderboard):
                    self._on_leaderboard(msg)
                elif isinstance(msg, SessionEvent):
                    self._on_event(msg)
                    if msg.event == "NEWS":
                        self.bot.on_news(self.name, msg.data or {})
                elif isinstance(msg, ErrorMsg):
                    self._on_reject(msg)
                elif isinstance(msg, OrderAck):
                    pass
        finally:
            self.bot.risk.on_disconnect(self.name)


# ── the plumbing ────────────────────────────────────────────────────────────
class FinaleBot(W10Bot):
    def __init__(self, owner: FinaleTrader, venue_urls: list[str] | None = None, links=None) -> None:
        super().__init__(owner, venue_urls, links)
        self.venues = [FinaleVenueClient(v.url, self) for v in self.venues]
        if not KEEP_LINKS:
            self.links = ()
            self.detector = LinkDetector(())
            self._wrap_detector()
        self.brain: FinaleBrain = owner.brain
        self.book_t: dict[str, float] = {}
        self._rate = max(self._rate, FINALE_ORDER_RATE)
        self._exits: list[tuple[float, Action]] = []
        self.fin = {"sent": 0, "sent_desk": 0, "sent_news": 0, "late": 0, "no_quote": 0, "stale": 0,
                    "not_ready": 0, "risk_or_quota": 0, "exits": 0, "by_venue": {}}

    # feeds ------------------------------------------------------------------
    def _on_trade(self, msg: TradeExecution) -> None:
        super()._on_trade(msg)
        if config.TEAM_ID not in (msg.buyer_id, msg.seller_id):
            self.brain.on_print(PRIMARY, msg.symbol, msg.buyer_id, msg.seller_id, msg.quantity)

    def _on_primary_snapshot(self, snap: BookSnapshot) -> None:
        super()._on_primary_snapshot(snap)
        self.book_t[snap.symbol] = time.monotonic()
        if snap.asset_type != "equity":
            self.risk.asset_types[snap.symbol] = snap.asset_type

    async def _on_session_event(self, msg: SessionEvent) -> None:
        await super()._on_session_event(msg)
        if msg.event == "NEWS":
            self.on_news(PRIMARY, msg.data or {})

    def on_news(self, venue: str, data: dict) -> None:
        t0 = time.perf_counter()
        a = self.brain.on_news(venue, data)
        self.dlog.write("finale", what="news_in", venue=venue, symbol=data.get("symbol"), id=data.get("id"),
                        headline=str(data.get("headline", ""))[:160], decision=(a.side if a else "none"),
                        why=(a.why if a else "abstain/dup/throttle"),
                        model_us=round((time.perf_counter() - t0) * 1e6, 1))
        if a is not None:
            self._pending_news.append(a)

    # execution --------------------------------------------------------------
    def _client(self, venue: str):
        return None if venue == PRIMARY else next((v for v in self.venues if v.name == venue), None)

    def _venue_ready(self, venue: str) -> bool:
        if venue == PRIMARY:
            return self._ws is not None and self._session_open and not self.auction and self._owner.books_ready
        v = self._client(venue)
        return bool(v) and v.ready()

    def _quote(self, venue: str, sym: str) -> tuple[float | None, float | None, float]:
        if venue == PRIMARY:
            bid, ask = self._primary_quote(sym)
            return bid, ask, self.book_t.get(sym, -1e9)
        v = self._client(venue)
        if v is None:
            return None, None, -1e9
        bid, ask = v.quote(sym)
        return bid, ask, v.book_t.get(sym, -1e9)

    def _taker_bp(self, venue: str) -> float | None:
        if venue == PRIMARY:
            t = self.risk.taker.get(PRIMARY)
        else:
            v = self._client(venue)
            t = v.taker if v else None
        return None if t is None else 1e4 * t

    async def execute(self, a: Action, now: float | None = None) -> bool:
        """One finale action -> at most one risk-checked IOC. Never raises."""
        now = time.monotonic() if now is None else now
        st = self.fin
        if a.kind != "exit" and now > a.deadline:
            st["late"] += 1
            return False
        if not self._venue_ready(a.venue):
            st["not_ready"] += 1
            return False
        bid, ask, t_book = self._quote(a.venue, a.symbol)
        if not (bid and ask) or bid >= ask:
            st["no_quote"] += 1
            return False
        if now - t_book > BOOK_STALE_S:
            st["stale"] += 1
            return False
        mode = a.mode
        if a.kind in ("news", "exit"):
            fee = self._taker_bp(a.venue)
            cap = self._owner.cfg.news_take_max_bp
            mode = "take" if (fee is not None and fee <= cap) else "touch"
        elif a.kind == "desk" and mode == "take":
            fee = self._taker_bp(a.venue)
            if fee is None or fee > self._owner.cfg.desk_take_max_bp:
                mode = "touch"
        if mode == "take":
            px = ask if a.side == "buy" else bid
        else:
            px = bid if a.side == "buy" else ask
        purpose = "flatten" if a.kind == "exit" else "strategy"
        if mode == "touch" and a.kind == "news":
            a.qty = 1                    # the side is what is scored; 1 share caps an unexpected 400 bp fill
        why = f"FINALE {a.kind}: {a.why} [{mode}]"
        try:
            if a.venue == PRIMARY:
                ok = await self._send_finale_primary(a.symbol, a.side, a.qty, px, why, purpose)
            else:
                v = self._client(a.venue)
                ok = bool(v) and await v.send_ioc(a.symbol, a.side, a.qty, px, why, purpose=purpose)
        except Exception:                                   # noqa: BLE001 — a send failure must not stop the loop
            logger.exception("FINALE send failed")
            ok = False
        lat_ms = round(1e3 * (now - a.created), 1)
        self.dlog.write("finale", what=a.kind, venue=a.venue, symbol=a.symbol, side=a.side, qty=a.qty,
                        price=round(px, 2), mode=mode, sent=bool(ok), why=a.why, latency_ms=lat_ms, **a.meta)
        if ok:
            st["sent"] += 1
            st[f"sent_{a.kind}"] = st.get(f"sent_{a.kind}", 0) + 1
            st["by_venue"][a.venue] = st["by_venue"].get(a.venue, 0) + 1
            if a.kind == "news" and mode == "take" and a.venue == PRIMARY:
                # (a secondary venue's news fill is closed by VenueClient.close_strays after the same hold)
                hold = self._owner.cfg.news_hold_s
                self._exits.append((now + hold, Action("exit", a.venue, a.symbol,
                                                       "sell" if a.side == "buy" else "buy", a.qty, "take",
                                                       f"close news position after {hold:.0f}s", now + hold,
                                                       now + hold + 60.0)))
        else:
            st["risk_or_quota"] += 1
        return bool(ok)

    async def _send_finale_primary(self, sym, side, qty, px, why, purpose) -> bool:
        """A finale IOC on the primary: the risk check (limits, stops, kill switch, halts, futures flat), W7Bot's
        token bucket and tape. Unlike week 8's link path, a sell need not be covered by inventory: a touch IOC
        cannot fill, and a news sell may go short inside the risk limits (borrow / SSR rejects are the venue's
        brakes, not errors)."""
        bid, ask = self._primary_quote(sym)
        d = self.risk.check(PRIMARY, sym, side, int(qty), float(px), self.positions(), bid=bid, ask=ask,
                            purpose=purpose)
        if not d.ok or self.auction or not self._owner.tradeable(sym) or not self._has_token():
            return False
        self._tokens -= 1.0
        self.n_sent += 1
        self._last_symbol = sym
        order = PlaceOrder(team_id=config.TEAM_ID, symbol=sym, side=side, order_type="ioc",
                           price=round(px, 2), quantity=int(d.qty))
        if self.tape:
            self.tape.order(order)
        self._order_why = why
        try:
            await self._send(order)
        finally:
            self._order_why = ""
        self.risk.on_order_sent(PRIMARY, sym, side, d.qty, px)
        logger.info("ORDER[primary] %s %d %s @ %.2f (%s)", side, d.qty, sym, px, why)
        return True

    def _venue_pos(self, venue: str, sym: str) -> int:
        if venue == PRIMARY:
            return int(self.portfolio.positions.get(sym, 0))
        v = self._client(venue)
        return int(v.positions.get(sym, 0)) if v else 0

    async def finale_step(self, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        sent = 0
        for a in self.brain.poll(now):
            sent += await self.execute(a, now)
        while self._pending_news:
            sent += await self.execute(self._pending_news.popleft(), now)
        keep = []
        for due_t, ex in self._exits:
            if due_t > now:
                keep.append((due_t, ex))
                continue
            if now > ex.deadline:                    # nothing to close in time: drop it
                continue
            pos = self._venue_pos(ex.venue, ex.symbol)
            if not (pos > 0 if ex.side == "sell" else pos < 0):
                keep.append((due_t, ex))             # the fill (if any) has not arrived yet: look again
                continue
            ex.qty = min(ex.qty, abs(pos))
            if await self.execute(ex, now):
                self.fin["exits"] += 1
                sent += 1
            else:
                keep.append((due_t, ex))             # quota / risk said not now: retry until the deadline
        self._exits = keep
        return sent

    # week 8's link loop, safe with the links off ----------------------------
    async def _link_pass(self) -> None:
        """One pass of W8Bot._link_loop. Week 8 computed the stray hold as max(link lags), which raises on the
        finale preset's empty link set and would end the loop on its first pass with a secondary venue up."""
        while self._event_q:
            v, d = self._event_q.popleft()
            if not EVENTS_ON:
                continue                                    # finale preset: no calendar-event trades
            try:
                await self.event_trade(d, only=v)
            except Exception:                               # noqa: BLE001
                logger.exception("EVENT trade failed")
        while self._link_q:
            t, ln, r, side = self._link_q.popleft()
            if time.monotonic() - t > ln.lag - _w8.LINK_DEADLINE_MARGIN_S:
                self.stats["late"] += 1
                continue
            await self.send_link(ln, r, side)
        hold = (max(ln.lag for ln in self.links) + _w8.LINK_EXIT_AFTER_S) if self.links \
            else self._owner.cfg.news_hold_s
        for v in self.venues:
            await v.close_strays(hold)

    async def _link_loop(self) -> None:
        self._link_evt = asyncio.Event()
        while True:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._link_evt.wait(), timeout=0.5)
            self._link_evt.clear()
            try:
                await self._link_pass()
            except Exception:                               # noqa: BLE001 — the loop must not die
                logger.exception("LINK loop error")
            if time.monotonic() - self._stats_t >= _w8.STATS_EVERY_S:
                self._stats_t = time.monotonic()
                logger.info("LINK STATS %s", self.stats_line())

    async def _finale_loop(self) -> None:
        while True:
            try:
                if not self.risk.killed:
                    await self.finale_step()
                else:
                    self.brain.poll()                       # keep the tracker flushed; no orders while killed
            except Exception:                               # noqa: BLE001 — the loop must not die
                logger.exception("FINALE loop error")
            await asyncio.sleep(FINALE_LOOP_S)

    def state(self) -> dict:
        s = super().state()
        s["finale"] = {**self.brain.stats, **{k: v for k, v in self.fin.items() if k != "by_venue"},
                       "by_venue": dict(self.fin["by_venue"]), "desk_prints": self.brain.tracker.n_prints,
                       "desk_groups": self.brain.tracker.n_groups, "futures": sorted(self.risk.asset_types),
                       "loop_alive": bool(getattr(self, "_finale_task", None)) and not self._finale_task.done()}
        return s

    async def run(self) -> None:
        from collections import deque
        self._pending_news: deque[Action] = deque()
        o: FinaleTrader = self._owner
        logger.info("FINALE BOT %s team=%s desk=%s news=%s base=%s links=%s cfg=%s",
                    code_version(), config.TEAM_ID, o.brain.desk.name, o.brain.news.name,
                    BASE_STRATEGY, KEEP_LINKS, o.cfg)
        task = asyncio.create_task(self._finale_loop())

        def _alarm(t: asyncio.Task) -> None:
            if not t.cancelled() and t.exception() is not None:
                logger.critical("FINALE LOOP DIED: %r — no desk/news orders until restart", t.exception())
        task.add_done_callback(_alarm)
        self._finale_task = task
        try:
            await super().run()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _run(trader: FinaleTrader) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    raw = os.environ.get("W8_VENUES", "").strip()
    primary = config.EXCHANGE_URL
    ports = [p for p in raw.split(",") if p.strip()] if raw else discover_ports(primary)
    urls = [venue_url(p, primary) for p in ports]
    urls = [u for u in urls if u.rstrip("/") != primary.rstrip("/")]
    asyncio.run(FinaleBot(trader, urls).run())


if __name__ == "__main__":
    try:
        _run(FinaleTrader())
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")
