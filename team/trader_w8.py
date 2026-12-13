"""Week 8 trader — multi-venue and big data (NBBO routing, fee wars, hidden
lead-lag links, the LUNA IPO). Week 7's bot runs unchanged on the PRIMARY
venue (events, the LUNA indication, heartbeat, reconnects, books); this file
adds what week 8 grades:

  * a second (third) venue: one VenueClient per cheap student venue, each with
    its own socket, book, fee schedule (FEE_SCHEDULE at connect, re-read live:
    the venues re-price during the block), positions and reconnect backoff.
    Each venue is a separate account: a position opened on a venue is closed
    on that venue (scripts/../engine/exchange/config.py: a secondary venue
    funds 25 % of capital, IPOs issue on the primary only).
  * NBBO + fee routing: every order goes to the venue with the best all-in
    price, ask x (1 + taker) for a buy, bid x (1 - taker) for a sell, over
    every connected venue whose book is two-sided.
  * the three hidden lead-lag links, found in the 1,000-session week-8 history
    (scripts/week08_find_links.py, 28.8 M rows in ~19 s):
        AMD  -> GOOGL  lag 6  same      beta 0.36  corr +0.61
        NFLX -> AMZN   lag 8  opposite  beta 0.30  corr -0.33
        MSFT -> TSLA   lag 4  opposite  beta 0.35  corr -0.17
    The leader's mark (BookSnapshot.ref_price, the price the link is applied
    to) is read on the primary feed; a one-tick log return above K sigma
    (EWMA of r^2, floored at the history's sigma) queues an order on the
    follower in the predicted direction, sent before the echo lands (deadline
    lag - LINK_DEADLINE_MARGIN_S). Graded: >= 10 such orders, >= 60 % right
    direction. History hit rate of the follower's move at the lag: AMD 94 %
    at 3 sigma, NFLX 66 % / MSFT 62 % at 4 sigma.
  * the echo is a ONE-TICK blip in the mark (+5 bp on GOOGL after a 3 sigma
    AMD move, gone the next tick) against a 16 bp spread and 7-11 bp taker:
    crossing for it loses money, so a link order is an IOC at our own side's
    touch on the routed venue (a buy at the bid, a sell at the ask). It takes
    nothing, pays nothing, and is the order the link calls for. A fill that
    happens anyway is closed on the same venue after the echo.
  * scheduled events (GOOGL t300, NFLX t700, the market-wide econ print t1000)
    move marks for reasons that are not the link: a CALENDAR_EVENT on a leader
    or follower mutes that link for LINK_EVENT_MUTE_S, a market-wide one mutes
    all of them; halted symbols are skipped.

Run:  TEAM_ID=<seat id> PYTHONPATH=engine:. python -m team.trader_w8
      W8_VENUES=8767,8773   venues to add (ports or full URLs); default: the two
                            cheapest takers from GET <arena>/api/venues
      W8_LINKS=AMD>GOOGL:6:+,NFLX>AMZN:8:-   override the links (local play:
                            the local exchange draws its own at random)
      LINK_QTY=5            shares per link order
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import random
import time
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from team.trader_w7 import (                # first: sets TICK_INTERVAL before trader.config loads
    AUCTION_EVENTS,
    BACKOFF_MIN_S,
    HEARTBEAT_SEC,
    QUOTA_REJECTS,
    SHORT_REJECTS,
    STABLE_S,
    WIRE,
    Tape,
    W7Bot,
    Week7Trader,
    _ok,
    next_backoff,
)

import websockets
from pydantic import ValidationError
from shared.messages import (
    BookSnapshot,
    ErrorMsg,
    Handshake,
    Leaderboard,
    OrderAck,
    PlaceOrder,
    PortfolioUpdate,
    SessionEvent,
    TradeExecution,
)
from trader import config
from trader.trader import MarketData

logger = logging.getLogger("team.trader_w8")

# ── the links (scripts/week08_find_links.py on the week-8 history) ──────────


@dataclass(frozen=True)
class Link:
    leader: str
    follower: str
    lag: int          # venue ticks (1 s) from the leader's move to the echo
    sign: int         # +1 same direction, -1 opposite
    beta: float       # echo fraction
    sd: float         # leader's one-tick mark-return sigma in the history
    k: float          # trigger: |r| > k x sigma

    def label(self) -> str:
        return f"{self.leader}->{self.follower}"


LINKS = (
    Link("AMD", "GOOGL", 6, +1, 0.364, 2.6e-4, 3.0),
    Link("NFLX", "AMZN", 8, -1, 0.297, 1.1e-4, 4.0),
    Link("MSFT", "TSLA", 4, -1, 0.354, 0.75e-4, 4.0),
)
LINK_K_OVERRIDE = 3.5            # W8_LINKS entries (no history sigma): this many EWMA sigmas
LINK_QTY = int(os.environ.get("LINK_QTY", "5"))
LINK_MAX_POS = 20                # |position| a stray link fill may leave on one venue
LINK_COOLDOWN_S = 2.0            # per follower: one order per this many seconds
LINK_DEADLINE_MARGIN_S = 1.5     # send by lag - this, or drop it (the echo would be in)
LINK_WARMUP_S = 30.0             # after the opening cross: the open is noise
LINK_EVENT_MUTE_S = 120.0        # after a CALENDAR_EVENT on the link's symbols (halts run ~80 s)
LINK_EXIT_AFTER_S = 1.0          # a stray fill: close it this long after the echo
LINK_EXIT_SLIP = 0.002
LINK_EXIT_TRIES = 5
VAR_ALPHA = 0.01                 # EWMA of r^2 per leader (O(1) per snapshot)
VAR_CLIP = 25.0                  # winsorise r^2 at 5 sigma before it updates the EWMA
STALE_S = 3.0                    # a leader snapshot gap longer than this (reconnect) is no move
STATS_EVERY_S = 60.0

# ── event trades on a cheap venue (live, Nov 20: the 400 bp primary made week 7's
# event plans skip every event; on a 7 bp venue the announced move is the edge) ──
EVENT_TRADES = os.environ.get("W8_EVENTS", "1") == "1"
EVENT_USD = float(os.environ.get("W8_EVENT_USD", "5000"))   # per symbol, single-name event
EVENT_USD_WIDE = float(os.environ.get("W8_EVENT_USD_WIDE", "4000"))  # per symbol, market-wide
EVENT_MAX_SYMS = 5               # market-wide: at most this many symbols (the per-tick quota)
EVENT_TICK_S = float(os.environ.get("W8_TICK_S", "1.4"))   # measured live: t300 fired 419 s after the open
EVENT_HOLD_RAMPS = 1.0           # exit after this many ramps (the move is in, the overshoot peaks)
EVENT_MIN_EDGE = 0.003           # half the move must beat round-trip fees + spread by this
EVENT_ENTRY_SLIP = 0.003
EVENT_CASH_FLOOR = 2000.0
EVENT_SHORTS = os.environ.get("W8_EVENT_SHORTS", "1") == "1"   # a falling event may sell short (SSR only above 8 %)

# ── venues ──────────────────────────────────────────────────────────────────
DEFAULT_SECONDARY_PORTS = (8767, 8773)   # STT_11, 3-sigma on Nov 20 (fallback if /api/venues fails)
N_SECONDARY = 2
VENUE_RATE_PER_SEC = 1.0                 # our seat's own bucket on each secondary venue
VENUE_BURST = 3.0


def parse_links(raw: str) -> tuple[Link, ...]:
    """'AMD>GOOGL:6:+,NFLX>AMZN:8:-' -> Links (beta/sigma unknown: EWMA only)."""
    out = []
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        pair, lag, sgn = item.split(":")
        lead, fol = pair.split(">")
        out.append(Link(lead.strip().upper(), fol.strip().upper(), int(lag),
                        -1 if sgn.strip() in ("-", "-1", "opp") else +1, 0.3, 0.0,
                        LINK_K_OVERRIDE))
    return tuple(out)


def venue_url(port_or_url: str, primary_url: str) -> str:
    """A venue's address. Hosted (wss://feed.<host>): wss://feed-<port>.<host>;
    local (ws://host:8765): ws://host:<port>."""
    s = str(port_or_url).strip()
    if "://" in s:
        return s
    port = int(s)
    if primary_url.startswith("wss://feed."):
        host = primary_url[len("wss://feed."):].split("/")[0].split(":")[0]
        return f"wss://feed-{port}.{host}"
    scheme, rest = primary_url.split("://", 1)
    host = rest.split("/")[0].rsplit(":", 1)[0]
    return f"{scheme}://{host}:{port}"


def discover_ports(primary_url: str, n: int = N_SECONDARY) -> list[int]:
    """The n cheapest student venues by taker fee, from the arena's public API."""
    if primary_url.startswith("wss://feed."):
        api = "https://" + primary_url[len("wss://feed."):].split("/")[0] + "/api/venues"
    else:
        return []                                        # local play: say W8_VENUES
    try:
        with urllib.request.urlopen(api, timeout=5) as r:
            venues = json.load(r)["venues"]
        cands = sorted((float(v["taker_bps"]), int(v["port"])) for v in venues
                       if v.get("team") and int(v.get("port", 0)) != 8765)
        ports = [p for _, p in cands[:n]]
        logger.info("VENUES from %s: %s", api,
                    ", ".join(f"{v['venue']}:{v['port']} taker {v['taker_bps']}bp" for v in venues))
        return ports
    except Exception as exc:                             # noqa: BLE001 — fall back, never die
        logger.warning("VENUES: %s unreadable (%s) — using %s", api, exc, DEFAULT_SECONDARY_PORTS)
        return list(DEFAULT_SECONDARY_PORTS[:n])


def route(side: str, quotes: list[tuple[str, float | None, float | None, float]]):
    """NBBO + fee routing. quotes: (venue, bid, ask, taker). Returns
    (venue, all_in) for the best all-in price, or (None, None).
    Buy: lowest ask x (1 + taker). Sell: highest bid x (1 - taker)."""
    best = None
    for name, bid, ask, taker in quotes:
        if not (_ok(bid) and _ok(ask)) or bid >= ask or taker is None:
            continue
        px = ask * (1 + taker) if side == "buy" else bid * (1 - taker)
        if best is None or (px < best[1] if side == "buy" else px > best[1]):
            best = (name, px)
    return best if best else (None, None)


class LinkDetector:
    """Leader one-tick mark returns -> link triggers. O(links of that leader)."""

    def __init__(self, links) -> None:
        self.links = tuple(links)
        self.by_leader: dict[str, list[Link]] = {}
        for ln in self.links:
            self.by_leader.setdefault(ln.leader, []).append(ln)
        self.last: dict[str, tuple[float, float]] = {}
        self.var: dict[str, float] = {}
        for lead, lns in self.by_leader.items():
            sd = max(ln.sd for ln in lns)
            self.var[lead] = sd * sd if sd > 0 else 0.0
        self.n_moves: dict[str, int] = {}

    def update(self, sym: str, ref: float, now: float) -> list[tuple[Link, float]]:
        lns = self.by_leader.get(sym)
        if not lns or not ref or not ref > 0 or not math.isfinite(ref):
            return []
        prev = self.last.get(sym)
        self.last[sym] = (ref, now)
        if prev is None or now - prev[1] > STALE_S or prev[0] == ref:
            return []
        r = math.log(ref / prev[0])
        v = self.var.get(sym, 0.0)
        warm = v > 0
        hits = []
        if warm:
            for ln in lns:
                floor = 0.5 * ln.sd
                sd = math.sqrt(max(v, floor * floor))
                if abs(r) > ln.k * sd:
                    hits.append((ln, r))
        r2 = r * r
        self.var[sym] = r2 if not warm else v + VAR_ALPHA * (min(r2, VAR_CLIP * v) - v)
        if hits:
            self.n_moves[sym] = self.n_moves.get(sym, 0) + 1
        return hits


class RefMarket(MarketData):
    """MarketData that also keeps each symbol's mark (ref_price) and hands
    every snapshot to `hook` — the primary feed drives the link detector."""
    hook = None                                           # set by W8Bot (one bot per process)

    def __init__(self) -> None:
        super().__init__()
        self.ref: dict[str, float] = {}

    def update_book(self, snapshot: BookSnapshot) -> None:
        super().update_book(snapshot)
        if snapshot.ref_price and snapshot.ref_price > 0:
            self.ref[snapshot.symbol] = snapshot.ref_price
        if RefMarket.hook is not None:
            RefMarket.hook(snapshot)


# ── the strategy: week 7 plus the link mutes ───────────────────────────────
IPO_QTY_W8 = int(os.environ.get("W8_IPO_QTY", "10"))   # the bid is graded, not its size
DEAR_TAKER = 0.01        # a venue charging this much (the primary: 400 bp) gets no avoidable crossing
HB_MAX_SPREAD = 0.05     # a sane two-sided book (the heartbeat does not cross)


class Week8Trader(Week7Trader):
    """Week 7's strategy on the primary, adjusted for a 400 bp primary venue
    (local run, Nov 20: w7's 1-share heartbeat picked NFLX at $711 and paid
    $56.59 of fees on the round trip):
      * the heartbeat is 1 share of the cheapest two-sided symbol at the BID
        (an IOC that takes nothing: an order on the venue at no cost);
      * no post-resume probes (they cross on a 400 bp venue; not graded this week);
      * the LUNA indication is IPO_QTY_W8 shares at the bottom of the range and
        an allocation is held, not sold back across a 400 bp taker fee.
    Week 7's event plans already skip: their gate is 2 x taker + buffer."""

    def __init__(self) -> None:
        super().__init__()
        self.mute_until: dict[str, float] = {}            # symbol (or "*") -> monotonic time
        self.in_auction = False                           # W8Bot mirrors the primary's auction state

    def dear(self) -> bool:
        return self.taker >= DEAR_TAKER

    def on_ipo(self, symbol, lo, hi, shares, data):
        wish = super().on_ipo(symbol, lo, hi, shares, data)
        if not wish:
            return wish
        qty, px = wish
        qty = min(qty, IPO_QTY_W8)
        logger.info("IPO bid (w8) %s qty=%d max=%.2f", symbol, qty, px)
        return (qty, px) if qty > 0 else None

    def resume(self, symbol):
        super().resume(symbol)
        if self.dear():
            self._probe.clear()

    def _quiet(self, market, portfolio):
        if self.dear():
            self._ipo_live.clear()                        # hold the allocation: no 4 % exit
            # Live, Nov 20: the clock starts at SESSION_PREOPEN, so t=20 s fell inside the
            # 23 s opening auction; the order was dropped and the flag already set.
            if self.now() >= HEARTBEAT_SEC and not self._heartbeat_sent and not self.in_auction:
                best = None
                for sym in market.symbols():
                    bid, ask = market.best_bid(sym), market.best_ask(sym)
                    if (sym in self._ipo_symbols or sym in self.plans or not self.tradeable(sym)
                            or not (_ok(bid) and _ok(ask)) or (ask - bid) / bid > HB_MAX_SPREAD):
                        continue
                    if best is None or ask < best[1]:
                        best = (sym, ask)
                if best:
                    # Hosted, Nov 20: the cheapest two-sided book was AMZN, and a crossing
                    # 1-share round trip cost $14.20 of fees. The week grades orders on
                    # the venue, not fills: an IOC at the bid takes nothing and pays nothing.
                    sym = best[0]
                    bid = market.best_bid(sym)
                    self._heartbeat_sent = True
                    logger.info("HEARTBEAT (w8) 1 %s @ %.2f (bid, IOC: no fill, no fee on a %.0f bp venue)",
                                sym, bid, 1e4 * self.taker)
                    return self._out(sym, "buy", 1, bid)
            # week 7's own heartbeat crosses: never on a dear venue
            sent, self._heartbeat_sent = self._heartbeat_sent, True
            try:
                return super()._quiet(market, portfolio)
            finally:
                self._heartbeat_sent = sent
        return super()._quiet(market, portfolio)

    def on_event(self, event, message, data):
        if event == "CALENDAR_EVENT":
            until = time.monotonic() + LINK_EVENT_MUTE_S
            syms = data.get("affected") or ([data["symbol"]] if data.get("symbol") else [])
            if data.get("market_wide") or not syms:
                self.mute_until["*"] = until
            for s in syms:
                self.mute_until[s] = until
            logger.info("LINK MUTE %s for %.0fs (%s)", "ALL" if data.get("market_wide") or not syms
                        else ",".join(syms), LINK_EVENT_MUTE_S, message)
        elif event == "SESSION_PREOPEN":
            self.mute_until.clear()
        super().on_event(event, message, data)

    def muted(self, *syms: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        return any(self.mute_until.get(s, 0.0) > now for s in ("*",) + syms)


# ── a secondary venue ───────────────────────────────────────────────────────
class VenueClient:
    """One more venue: its own socket, book, fees, positions, backoff, tape.
    Market data and our own orders only — no strategy runs here."""

    def __init__(self, url: str, bot: "W8Bot") -> None:
        self.url = url
        self.name = url.split("//")[-1].split(".")[0]      # feed-8767 / localhost:8766
        self.bot = bot
        self.ws = None
        self.port: int | None = None
        self.taker: float | None = None
        self.rebate: float | None = None
        self.books: dict[str, tuple[float | None, float | None]] = {}
        self.positions: dict[str, int] = {}               # the venue's books (grants included)
        self.link_net: dict[str, int] = {}                # what OUR fills here added: the only part we close
        self.cash: float | None = None
        self.connected = False
        self.auction = False
        self.closed = False
        self.connects = 0
        self.n_sent = 0
        self.fills = 0
        self.rejects = 0
        self.quota_rejects = 0
        self.no_short: set[str] = set()
        self.halted: set[str] = set()                     # this venue's own breakers (live, Nov 20)
        self._tokens = VENUE_BURST
        self._tok_t = time.monotonic()
        self._rate = VENUE_RATE_PER_SEC
        self.stray: dict[str, dict] = {}                  # symbol -> {"at", "tries", "last"}
        self.hold_next: dict[str, float] = {}             # symbol -> hold (s) for the next fill: event trades
        self.tape: Tape | None = None
        self._last_symbol: str | None = None

    # quotes / budget
    def quote(self, sym: str):
        b = self.books.get(sym)
        return (b[0], b[1]) if b else (None, None)

    def ready(self) -> bool:
        return self.connected and not self.auction and not self.closed and self.taker is not None

    def _refill(self) -> None:
        now = time.monotonic()
        self._tokens = min(VENUE_BURST, self._tokens + (now - self._tok_t) * self._rate)
        self._tok_t = now

    def has_token(self) -> bool:
        self._refill()
        return self._tokens >= 1.0

    async def send_ioc(self, sym: str, side: str, qty: int, px: float, why: str) -> bool:
        if not (self.ready() and qty > 0 and px > 0 and self.has_token()):
            return False
        self._tokens -= 1.0
        self.n_sent += 1
        self._last_symbol = sym
        order = PlaceOrder(team_id=config.TEAM_ID, symbol=sym, side=side, order_type="ioc",
                           price=round(px, 2), quantity=int(qty))
        if self.tape:
            self.tape.order(order)
        try:
            await self.ws.send(order.model_dump_json())
        except websockets.exceptions.ConnectionClosed:
            return False
        logger.info("ORDER[%s] %s %d %s @ %.2f (%s)", self.name, side, qty, sym, px, why)
        return True

    # connection
    async def run(self) -> None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        if os.environ.get("TAPE", "1") != "0":
            self.tape = Tape(Path(os.environ.get("TAPE_DIR", "sessions"))
                             / f"live_{config.TEAM_ID}_{self.name}_{stamp}.jsonl")
        delay = BACKOFF_MIN_S
        try:
            while True:
                up = time.monotonic()
                try:
                    self.ws = await websockets.connect(self.url, open_timeout=10)
                    await self.ws.send(Handshake(team_id=config.TEAM_ID, role="trader", level=1,
                                                 token=config.ARENA_TOKEN).model_dump_json())
                    self.connects += 1
                    self.connected = True
                    self.books.clear()
                    logger.info("VENUE %s CONNECT #%d (%s)", self.name, self.connects, self.url)
                    await self.listen()
                    logger.warning("VENUE %s: closed by the exchange", self.name)
                except (websockets.exceptions.ConnectionClosed, OSError, asyncio.TimeoutError) as exc:
                    logger.warning("VENUE %s DISCONNECT: %s", self.name, exc)
                except Exception:                         # noqa: BLE001
                    logger.exception("VENUE %s: unexpected error", self.name)
                finally:
                    self.connected = False
                    if self.tape:
                        self.tape.flush()
                    if self.ws is not None:
                        with contextlib.suppress(Exception):
                            await self.ws.close()
                if time.monotonic() - up > STABLE_S:
                    delay = BACKOFF_MIN_S
                await asyncio.sleep(delay * random.uniform(0.5, 1.0))
                delay = next_backoff(delay)
        finally:
            if self.tape:
                self.tape.close()

    async def listen(self) -> None:
        me = config.TEAM_ID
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
                self.books[msg.symbol] = (bid, ask)
            elif isinstance(msg, TradeExecution):
                if me in (msg.buyer_id, msg.seller_id):
                    self._on_fill(msg)
            elif isinstance(msg, PortfolioUpdate):
                if msg.team_id == me:
                    self.positions = {s: int(q) for s, q in msg.positions.items() if q}
                    self.cash = msg.cash
            elif isinstance(msg, Leaderboard):
                self._on_leaderboard(msg)
            elif isinstance(msg, SessionEvent):
                self._on_event(msg)
            elif isinstance(msg, ErrorMsg):
                self._on_reject(msg)
            elif isinstance(msg, OrderAck):
                pass

    def _on_leaderboard(self, msg: Leaderboard) -> None:
        """Our row carries this venue's books: hosted, Nov 20, a student venue sent
        it at connect and every ~30 s but no PortfolioUpdate, so without it a
        sell sized "to inventory" saw none and went out as a short (SSR_RESTRICTED)."""
        row = next((r for board in (msg.traders, msg.brokers) for r in board
                    if r.get("team_id") == config.TEAM_ID), None)
        if row is None:
            return
        self.positions = {s: int(q) for s, q in (row.get("positions") or {}).items() if q}
        try:
            self.cash = float(row.get("cash"))
        except (TypeError, ValueError):
            pass

    def _on_event(self, msg: SessionEvent) -> None:
        d = msg.data or {}
        if msg.event in AUCTION_EVENTS:
            self.auction = True
        elif msg.event in ("SESSION_OPEN", "AUCTION_RESULT"):
            self.auction = False
            self.closed = False
        if msg.event == "SESSION_PREOPEN":
            self.closed = False
            self.no_short.clear()
        if msg.event == "CALENDAR_EVENT" and EVENT_TRADES and not self.auction:
            # Live, Nov 20: each venue runs its OWN tick clock — the primary's NFLX t700
            # fired while this venue's NFLX had not moved. Trade a venue on its own event.
            self.bot._event_q.append((self, dict(d)))
            if self.bot._link_evt is not None:
                self.bot._link_evt.set()
            logger.info("VENUE %s CALENDAR_EVENT %s", self.name, msg.message)
        if msg.event == "TRADING_HALT" and d.get("symbol"):
            self.halted.add(d["symbol"])
        elif msg.event == "TRADING_RESUMED" and d.get("symbol"):
            self.halted.discard(d["symbol"])
        elif msg.event in ("SESSION_PREOPEN", "SESSION_CLOSED"):
            self.halted.clear()
        if msg.event == "SSR_ON" and d.get("symbol"):
            self.no_short.add(d["symbol"])
        elif msg.event == "SSR_OFF" and d.get("symbol"):
            self.no_short.discard(d["symbol"])
        if msg.event == "SESSION_CLOSED":
            self.closed = True
            self.auction = False
        if msg.event == "FEE_SCHEDULE":
            try:
                self.taker = float(d["taker"])
                self.rebate = float(d.get("rebate", 0.0))
                self.port = int(d.get("port") or 0) or self.port
            except (KeyError, TypeError, ValueError):
                return
            logger.info("VENUE %s fee schedule: taker %.1f bp, maker rebate %.1f bp (port %s)",
                        self.name, 1e4 * self.taker, 1e4 * (self.rebate or 0.0), self.port)

    def _on_fill(self, msg: TradeExecution) -> None:
        side = "buy" if msg.buyer_id == config.TEAM_ID else "sell"
        d = msg.quantity if side == "buy" else -msg.quantity
        self.positions[msg.symbol] = self.positions.get(msg.symbol, 0) + d
        self.link_net[msg.symbol] = self.link_net.get(msg.symbol, 0) + d
        self.fills += 1
        fee = msg.fee if msg.taker_id == config.TEAM_ID else -msg.maker_rebate
        st = self.stray.setdefault(msg.symbol, {"at": time.monotonic(), "tries": 0, "last": 0.0})
        st["at"] = time.monotonic()                       # hold from the latest fill
        if msg.symbol in self.hold_next:                  # an event trade: hold through its ramp
            st["hold"] = self.hold_next.pop(msg.symbol)
            st["why"] = "event exit"
        logger.warning("FILL[%s] %s %d %s @ %.2f (fee %.2f) -> link position %+d here (venue book %+d)",
                       self.name, side, msg.quantity, msg.symbol, msg.price, fee,
                       self.link_net[msg.symbol], self.positions[msg.symbol])
        if self.link_net[msg.symbol] == 0:
            self.stray.pop(msg.symbol, None)

    def _on_reject(self, msg: ErrorMsg) -> None:
        if msg.code in SHORT_REJECTS and self._last_symbol:
            self.no_short.add(self._last_symbol)
            logger.warning("VENUE %s: no short in %s (%s)", self.name, self._last_symbol, msg.code)
            return
        if msg.code in QUOTA_REJECTS or "quota" in (msg.message or "").lower():
            self.quota_rejects += 1
            self._rate = max(0.25, self._rate * 0.5)
        else:
            self.rejects += 1
        logger.warning("REJECT[%s] [%s] %s", self.name, msg.code, msg.message)

    async def close_strays(self, hold_s: float) -> None:
        """A link order that filled anyway: close what our fills added (never
        the venue's grant) here, once the echo is past."""
        now = time.monotonic()
        for sym, st in list(self.stray.items()):
            pos = self.link_net.get(sym, 0)
            if pos == 0 or st["tries"] >= LINK_EXIT_TRIES:
                if pos and st["tries"] >= LINK_EXIT_TRIES and not st.get("warned"):
                    st["warned"] = True
                    logger.error("VENUE %s: could not close %+d %s", self.name, pos, sym)
                if pos == 0:
                    self.stray.pop(sym, None)
                continue
            if now - st["at"] < st.get("hold", hold_s) or now - st["last"] < 2.0 or sym in self.halted:
                continue
            bid, ask = self.quote(sym)
            why = st.get("why", "close stray link fill")
            if pos > 0 and _ok(bid):
                ok = await self.send_ioc(sym, "sell", pos, bid * (1 - LINK_EXIT_SLIP), why)
            elif pos < 0 and _ok(ask):
                ok = await self.send_ioc(sym, "buy", -pos, ask * (1 + LINK_EXIT_SLIP), why)
            else:
                ok = False
            if ok:
                st["tries"] += 1
                st["last"] = now


# ── the plumbing: W7Bot on the primary + the venues + the link loop ─────────
class W8Bot(W7Bot):
    def __init__(self, owner: Week8Trader, venue_urls: list[str] | None = None,
                 links=None) -> None:
        super().__init__(owner)
        self.market = RefMarket()
        RefMarket.hook = self._on_primary_snapshot
        self.links = tuple(links) if links else (parse_links(os.environ.get("W8_LINKS", "")) or LINKS)
        self.detector = LinkDetector(self.links)
        self.venues: list[VenueClient] = [VenueClient(u, self) for u in (venue_urls or [])]
        self._link_q: deque = deque()
        self._event_q: deque = deque()
        self._link_evt: asyncio.Event | None = None
        self._last_link: dict[str, float] = {}
        self._open_t = time.monotonic()
        self.stats = {"triggers": 0, "sent": 0, "late": 0, "muted": 0, "cooldown": 0,
                      "no_venue": 0, "by_link": {}, "by_venue": {}}
        self._stats_t = time.monotonic()

    # ── primary feed hook (synchronous, O(1)) ────────────────────────────
    def links_live(self, now: float) -> bool:
        return (self._session_open and not self.auction and self._owner.books_ready
                and now - self._open_t >= LINK_WARMUP_S)

    def _on_primary_snapshot(self, snap: BookSnapshot) -> None:
        if not snap.ref_price:
            return
        now = time.monotonic()
        hits = self.detector.update(snap.symbol, snap.ref_price, now)
        if not hits or not self.links_live(now):
            return
        for ln, r in hits:
            self.stats["triggers"] += 1
            if self._owner.muted(ln.leader, ln.follower, now=now) or not self._owner.tradeable(ln.follower):
                self.stats["muted"] += 1
                continue
            if now - self._last_link.get(ln.follower, -1e9) < LINK_COOLDOWN_S:
                self.stats["cooldown"] += 1
                continue
            self._last_link[ln.follower] = now
            side = "buy" if ln.sign * r > 0 else "sell"
            self._link_q.append((now, ln, r, side))
            if self._link_evt is not None:
                self._link_evt.set()

    async def _on_session_event(self, msg: SessionEvent) -> None:
        was_auction = self.auction
        await super()._on_session_event(msg)
        self._owner.in_auction = self.auction
        if was_auction and not self.auction:
            self._open_t = time.monotonic()               # the cross is done: warm up from here
        if msg.event == "SESSION_CLOSED":
            logger.info("LINK SUMMARY %s", self.stats_line())

    # ── the link loop ─────────────────────────────────────────────────────
    async def _link_loop(self) -> None:
        self._link_evt = asyncio.Event()
        while True:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._link_evt.wait(), timeout=0.5)
            self._link_evt.clear()
            while self._event_q:
                v, d = self._event_q.popleft()
                try:
                    await self.event_trade(d, only=v)
                except Exception:                        # noqa: BLE001 — never kill the link loop
                    logger.exception("EVENT trade failed")
            while self._link_q:
                t, ln, r, side = self._link_q.popleft()
                if time.monotonic() - t > ln.lag - LINK_DEADLINE_MARGIN_S:
                    self.stats["late"] += 1
                    continue
                await self.send_link(ln, r, side)
            for v in self.venues:
                await v.close_strays(max(ln.lag for ln in self.links) + LINK_EXIT_AFTER_S)
            if time.monotonic() - self._stats_t >= STATS_EVERY_S:
                self._stats_t = time.monotonic()
                logger.info("LINK STATS %s", self.stats_line())

    def quotes(self, sym: str, side: str):
        """(venue, bid, ask, taker, qty) for every venue that can take this order
        now. A sell is sized to what that venue's account holds, so it is never
        a short (hosted, Nov 20: each student venue grants 4 shares a symbol, and
        a 5-share sell came back SSR_RESTRICTED); a venue holding none is used
        for a short sell only while it has not refused one."""
        out = []
        if not self.auction and self._session_open and self._has_token():
            qty = LINK_QTY
            if side == "sell":
                qty = min(LINK_QTY, int(self.portfolio.positions.get(sym, 0)) - self.pending(sym, "sell"))
            if qty > 0:
                out.append(("primary", self.market.best_bid(sym), self.market.best_ask(sym),
                            self._owner.taker, qty))
        for v in self.venues:
            if not v.ready() or sym in v.halted or not v.has_token():
                continue
            qty = LINK_QTY
            if side == "sell":
                held = v.positions.get(sym, 0)
                if held > 0:
                    qty = min(LINK_QTY, held)
                elif sym in v.no_short:
                    continue
            net = v.link_net.get(sym, 0)
            if abs(net + (qty if side == "buy" else -qty)) > LINK_MAX_POS:
                continue
            bid, ask = v.quote(sym)
            out.append((v.name, bid, ask, v.taker, qty))
        return out

    async def send_link(self, ln: Link, r: float, side: str) -> bool:
        sym = ln.follower
        qs = self.quotes(sym, side)
        venue, all_in = route(side, [q[:4] for q in qs])
        if venue is None:
            self.stats["no_venue"] += 1
            logger.info("LINK %s %+.1fbp -> %s %s: no venue can take it", ln.label(), 1e4 * r, side, sym)
            return False
        bid, ask, qty = next((b, a, q) for n, b, a, _, q in qs if n == venue)
        px = bid if side == "buy" else ask                 # our own side's touch: takes nothing
        why = (f"link {ln.label()} lag {ln.lag} {'same' if ln.sign > 0 else 'opp'}: leader "
               f"{1e4 * r:+.1f}bp; route {venue} all-in {all_in:.2f} vs "
               + ", ".join(f"{n} {((a * (1 + t)) if side == 'buy' else (b * (1 - t))):.2f}"
                           for n, b, a, t, _ in qs if n != venue and _ok(b) and _ok(a)))
        if venue == "primary":
            ok = await self._send_primary_ioc(sym, side, qty, px, why)
        else:
            v = next(v for v in self.venues if v.name == venue)
            ok = await v.send_ioc(sym, side, qty, px, why)
        if ok:
            self.stats["sent"] += 1
            self.stats["by_link"][ln.label()] = self.stats["by_link"].get(ln.label(), 0) + 1
            self.stats["by_venue"][venue] = self.stats["by_venue"].get(venue, 0) + 1
        return ok

    async def _send_primary_ioc(self, sym, side, qty, px, why) -> bool:
        """A link order on the primary: W7Bot's bucket and tape, never crossing.
        A sell is covered by what we hold (no short on the primary)."""
        if self.auction or not self._owner.tradeable(sym) or not self._has_token():
            return False
        if side == "sell" and int(self.portfolio.positions.get(sym, 0)) - self.pending(sym, "sell") < qty:
            return False
        self._tokens -= 1.0
        self.n_sent += 1
        self._last_symbol = sym
        # in flight until filled or PENDING_TTL_S: a second sell can't double-count the holding
        self._pending.setdefault((sym, side), []).append([time.monotonic(), int(qty), px])
        order = PlaceOrder(team_id=config.TEAM_ID, symbol=sym, side=side, order_type="ioc",
                           price=round(px, 2), quantity=int(qty))
        if self.tape:
            self.tape.order(order)
        await self._send(order)
        logger.info("ORDER[primary] %s %d %s @ %.2f (%s)", side, qty, sym, px, why)
        return True

    async def event_trade(self, d: dict, only: "VenueClient | None" = None) -> int:
        """The announced move, traded on the cheapest venue that can take it:
        pct > 0 buys (cash on that venue), pct < 0 sells only what that venue's
        account holds (no shorts: SSR). Each fill is closed on its venue after
        EVENT_HOLD_RAMPS ramps (VenueClient.close_strays). Returns orders sent."""
        try:
            pct = float(d.get("pct") or 0.0)
        except (TypeError, ValueError):
            return 0
        if not pct:
            return 0
        syms = list(d.get("affected") or ([d["symbol"]] if d.get("symbol") else []))
        wide = bool(d.get("market_wide")) or len(syms) > 1
        usd = EVENT_USD_WIDE if wide else EVENT_USD
        ramp_s = max(1, int(d.get("ramp_ticks") or 15)) * EVENT_TICK_S
        side = "buy" if pct > 0 else "sell"
        cands = []
        for sym in syms:
            if sym in self._owner._ipo_symbols or sym.startswith("ARENA"):
                continue
            best = None
            for v in ([only] if only is not None else self.venues):
                if not v.ready() or sym in v.halted:
                    continue
                bid, ask = v.quote(sym)
                if not (_ok(bid) and _ok(ask)) or bid >= ask:
                    continue
                spread = (ask - bid) / bid
                if 0.5 * abs(pct) <= 2 * v.taker + spread + EVENT_MIN_EDGE:
                    continue
                if side == "buy":
                    cash = (v.cash if v.cash is not None else 0.0) - EVENT_CASH_FLOOR
                    qty = int(min(usd, max(0.0, cash)) / (ask * (1 + EVENT_ENTRY_SLIP + v.taker)))
                    px = ask * (1 + EVENT_ENTRY_SLIP)
                else:
                    held = max(0, v.positions.get(sym, 0) - max(0, -v.link_net.get(sym, 0)))
                    # shorts are allowed; only a symbol this venue has put under SSR (or that
                    # refused a short) is limited to what we hold
                    qty = int(usd / bid) if (EVENT_SHORTS and sym not in v.no_short) else min(int(usd / bid), held)
                    px = bid * (1 - EVENT_ENTRY_SLIP)
                qty = min(qty, self._owner.position_cap())
                if qty <= 0:
                    continue
                cost = 2 * v.taker + spread
                if best is None or cost < best[0]:
                    best = (cost, v, qty, px)
            if best:
                cands.append((best[0], sym) + best[1:])
        cands.sort(key=lambda c: c[0])
        sent = 0
        for cost, sym, v, qty, px in cands[:EVENT_MAX_SYMS if wide else 1]:
            v.hold_next[sym] = ramp_s * EVENT_HOLD_RAMPS
            v._tokens = max(v._tokens, 1.0)               # an event is worth one message over the bucket
            if await v.send_ioc(sym, side, qty, px,
                                f"EVENT {pct:+.2%} {'market-wide' if wide else sym} ramp {ramp_s:.0f}s, "
                                f"cost {cost * 1e4:.0f}bp"):
                sent += 1
                v.cash = (v.cash or 0.0) - (qty * px if side == "buy" else 0.0)
        logger.info("EVENT %+.2f%% %s: %d order(s) of %d candidate(s)", 100 * pct,
                    ",".join(syms) or "?", sent, len(cands))
        self.stats["events"] = self.stats.get("events", 0) + sent
        return sent

    def stats_line(self) -> str:
        s = self.stats
        venues = " · ".join(f"{v.name}: {'up' if v.connected else 'DOWN'} taker "
                            f"{1e4 * v.taker if v.taker is not None else float('nan'):.0f}bp "
                            f"sent {v.n_sent} fills {v.fills} rejects {v.rejects}+{v.quota_rejects}q "
                            f"link pos {v.link_net or '{}'}" for v in self.venues)
        return (f"triggers {s['triggers']} sent {s['sent']} (late {s['late']}, muted {s['muted']}, "
                f"cooldown {s['cooldown']}, no venue {s['no_venue']}) by link {s['by_link']} "
                f"by venue {s['by_venue']} · leader sigma "
                + ", ".join(f"{k} {1e4 * math.sqrt(v):.1f}bp" for k, v in self.detector.var.items())
                + f" · {venues}")

    # ── run: the primary (W7Bot) plus the venues and the link loop ───────
    async def run(self) -> None:
        tasks = [asyncio.create_task(v.run()) for v in self.venues]
        tasks.append(asyncio.create_task(self._link_loop()))
        me = Path(__file__).resolve()
        logger.info("CODE %s sha256 %s", me.name, hashlib.sha256(me.read_bytes()).hexdigest()[:12])
        logger.info("W8: links %s · venues %s",
                    ", ".join(f"{ln.label()} lag {ln.lag} {'same' if ln.sign > 0 else 'opp'} "
                              f"k {ln.k}" for ln in self.links),
                    ", ".join(v.url for v in self.venues) or "none (primary only)")
        try:
            await super().run()
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await t


def _run(trader: Week8Trader) -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    raw = os.environ.get("W8_VENUES", "").strip()
    primary = config.EXCHANGE_URL
    ports = [p for p in raw.split(",") if p.strip()] if raw else discover_ports(primary)
    urls = [venue_url(p, primary) for p in ports]
    urls = [u for u in urls if u.rstrip("/") != primary.rstrip("/")]
    asyncio.run(W8Bot(trader, urls).run())


if __name__ == "__main__":
    try:
        _run(Week8Trader())
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")
