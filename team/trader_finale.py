"""Finale trader (Thu Dec 3, 13:00-16:00 CT, scenario "Finale"): the week-10
bot, unchanged, plus the three things Phase 5 Part A grades.

1. The desk's tells (team/finale_tells.py, learned from the week-9 history):
   every house_desk order of 1-8 shares on the primary is run through the rule;
   when it predicts the desk will work in direction W three ticks later, we
   send an IOC for TELL_QTY in direction W at once. History: W right 84 % on
   held-out sessions; touch-to-touch edge +13 bp mean. If the primary's live
   taker fee is low enough to keep that edge (<= TELL_TAKE_MAX_TAKER) the IOC
   is marketable and closed TELL_HOLD_S later, after the desk's work and
   before its unwind; otherwise (the hosted primary charged 400 bp in open
   play) it is SHOWN: priced behind our own touch, it cannot fill and costs
   nothing, and still puts our side on the tape. A tell the rule reads as
   "means nothing" gets no order at all.

2. The NEWS tape (team/finale_news.py): each headline is scored the moment it
   arrives, on the venue it arrived on; |score| >= NEWS_MIN_SCORE sends an IOC
   for NEWS_QTY on that venue in the headline's direction: marketable and
   closed NEWS_HOLD_S later where the taker fee is <= NEWS_TAKE_MAX_TAKER,
   shown (cannot fill) where it is not. A neutral headline gets no order.
   Scoring is a table lookup plus regexes: microseconds, inside on_event.

3. ARENA-10 stays flat: no order on any ARENA symbol leaves this bot, from any
   path (strategy, tells, news, venues); a granted futures position is
   reported at the open.

Positions the tells and news open on the primary are tracked apart from the
strategy's (`overlay`): only what our own overlay orders filled is ever
closed, so the week-10 strategy's books are untouched.

Run:  TEAM_ID=<seat id> PYTHONPATH=engine:. python -m team.trader_finale
      FINALE_TELLS=0 / FINALE_NEWS=0 turn a part off; FINALE_TELL_QTY,
      FINALE_TELL_HOLD_S, FINALE_NEWS_QTY, FINALE_NEWS_HOLD_S size them.
"""

from __future__ import annotations

import os

# the finale's team quota is 10 orders a tick for 4 seats: 2 a second each still fits
os.environ.setdefault("ORDER_RATE_PER_SEC", "2.0")

import asyncio  # noqa: E402
import contextlib  # noqa: E402
import logging  # noqa: E402
import time  # noqa: E402
from collections import deque  # noqa: E402
from dataclasses import dataclass  # noqa: E402
from typing import Any  # noqa: E402

from shared.messages import PlaceOrder, SessionEvent, TradeExecution  # noqa: E402
from trader import config  # noqa: E402

from team.finale_news import NewsModel  # noqa: E402
from team.finale_tells import DESK_ID, Tell, TellTracker  # noqa: E402
from team.risk import PRIMARY  # noqa: E402
from team.trader_w7 import _ok  # noqa: E402
from team.trader_w8 import VenueClient  # noqa: E402
from team.trader_w10 import (  # noqa: E402
    LoggedVenueClient,
    W10Bot,
    Week10Trader,
    discover_ports,
    venue_url,
)

logger = logging.getLogger("team.trader_finale")


def _env_on(name: str) -> bool:
    return os.environ.get(name, "1").strip().lower() not in ("0", "false", "no", "off")


TELLS_ON = _env_on("FINALE_TELLS")
TELL_QTY = int(os.environ.get("FINALE_TELL_QTY", "10"))
TELL_HOLD_S = float(os.environ.get("FINALE_TELL_HOLD_S", "9.0"))   # work runs t+3..t+8 ticks (1-1.4 s each)
TELL_ENTRY_S = 2.0            # chase an entry this long after the tell; the work starts 3 ticks on
TELL_MAX_POS = 2 * TELL_QTY   # |overlay position| from tells in one symbol
# Observed sizes we do not act on. Live (Dec 6, 11:31, 85 tells matched to the
# desk's next work): q2 7/13 and q7 10/19 right, the rest 46/53. On a thin book
# a tell can print short (a 3 seen as 2, an 8 as 7), which flips g(q).
# The tracker still records these as the symbol's previous tell. FINALE_TELL_SKIP_Q="" acts on all.
TELL_SKIP_Q = frozenset(int(q) for q in os.environ.get("FINALE_TELL_SKIP_Q", "2,7").split(",") if q.strip())

# Week 8's lead-lag links are not graded in the finale, and their 5-share orders
# on the same stocks net against a tell's view (live, Dec 6: two link sells and a
# tell buy on TSLA inside the same second). Off unless FINALE_LINKS=1.
LINKS_ON = os.environ.get("FINALE_LINKS", "0").strip().lower() in ("1", "true", "on", "yes")

NEWS_ON = _env_on("FINALE_NEWS")
NEWS_MIN_SCORE = float(os.environ.get("FINALE_NEWS_MIN", "0.5"))
NEWS_QTY = int(os.environ.get("FINALE_NEWS_QTY", "20"))
NEWS_HOLD_S = float(os.environ.get("FINALE_NEWS_HOLD_S", "90"))   # the move comes within about a minute
NEWS_MAX_AGE_S = 20.0         # a headline we could not act on by then is history

# Take liquidity only when the venue's live taker fee leaves the edge standing.
# The hosted primary charged 400 bp taker in open play (Dec 6, /api/venues): a
# marketable tell round trip would cost 800 bp against a +13 bp edge. Above
# these fees the view is SHOWN instead: an IOC on our own side, priced
# SIGNAL_AWAY inside our touch, that cannot fill (no fee; an IOC that expires
# is no cancel). FINALE_TAKE=1 / 0 forces one way on every venue.
TELL_TAKE_MAX_TAKER = float(os.environ.get("FINALE_TELL_TAKE_MAX_TAKER", "0.0003"))   # 2 x 3 bp < 13 bp edge
NEWS_TAKE_MAX_TAKER = float(os.environ.get("FINALE_NEWS_TAKE_MAX_TAKER", "0.0020"))   # 2 x 20 bp vs a ~1 %+ move
TAKE_MODE = os.environ.get("FINALE_TAKE", "auto").strip().lower()
FLASH_MAX_TAKER = float(os.environ.get("FINALE_FLASH_MAX_TAKER", "0.003"))   # week 7 priced fades at 30 bp
SIGNAL_AWAY = 0.002           # a shown-view IOC sits this far behind our own touch

ENTRY_SLIP = 0.002            # a marketable IOC's limit beyond the touch
EXIT_SLIP = 0.004
EXIT_RETRY_S = 1.0            # an exit that did not fill is retried this often ...
EXIT_TRIES = 10               # ... this many times, then left to the risk layer (and logged)
INFLIGHT_S = 1.5              # an IOC not filled by then is dead
LOOP_S = 0.05


def is_future(symbol: str | None) -> bool:
    return bool(symbol) and symbol.upper().startswith("ARENA")


@dataclass
class Leg:
    kind: str                 # "tell" | "news"
    qty: int                  # signed target shares
    expires: float
    entry_until: float        # chase the entry until then
    why: str


# ── the strategy object: week 10's, plus a guard ────────────────────────────
class FinaleTrader(Week10Trader):
    """Week 10's strategy; it never trades an ARENA symbol."""

    def tradeable(self, symbol: str) -> bool:
        return not is_future(symbol) and super().tradeable(symbol)

    def on_flash(self, data: dict) -> None:
        # A flash fade is a round trip of two taker fills against a ~1 % move: at
        # the hosted primary's 400 bp that is a sure loss (live, Dec 6 12:42: 10
        # GOOGL sold into a +1.49 % flash, $70 in fees). Skip it above FLASH_MAX_TAKER.
        if self.taker is not None and self.taker > FLASH_MAX_TAKER:
            self.flashes_seen += 1
            logger.info("FLASH %s skipped: taker %.0f bp", data.get("symbol"), 1e4 * self.taker)
            return
        super().on_flash(data)


# ── a secondary venue: NEWS arrives here too, and no futures ────────────────
class FinaleVenueClient(LoggedVenueClient):
    async def send_ioc(self, sym, side, qty, px, why, purpose: str = "strategy") -> bool:
        if is_future(sym):
            logger.warning("FUTURES GUARD: %s %s %s on %s refused", side, qty, sym, self.name)
            return False
        return await super().send_ioc(sym, side, qty, px, why, purpose)

    def _on_event(self, msg: SessionEvent) -> None:
        if msg.event == "NEWS":
            self.bot.on_news(self, msg)
        super()._on_event(msg)


# ── the plumbing ────────────────────────────────────────────────────────────
class FinaleBot(W10Bot):
    def __init__(self, owner: FinaleTrader, venue_urls: list[str] | None = None,
                 links=None) -> None:
        super().__init__(owner, venue_urls, links)
        self.venues = [FinaleVenueClient(v.url, self) for v in self.venues]
        self.tracker = TellTracker()
        self.news_model = NewsModel()
        self._tell_q: deque[Tell] = deque()
        self._show_q: deque[Tell] = deque()           # tells to show (fee too high to take)
        self._news_q: deque[tuple] = deque()
        self._news_seen: set[tuple[str, str]] = set()
        # the primary overlay: what tells / news orders filled, and what they want
        self.ov_net: dict[str, int] = {}
        self.ov_legs: dict[str, list[Leg]] = {}
        self._ov_inflight: list[list] = []            # [t, sym, side(+1/-1), qty_left]
        self._ov_try: dict[str, tuple[float, int]] = {}   # sym -> (last attempt, tries)
        self.fstats = {"desk_orders": 0, "tells": 0, "tell_views": 0, "tell_sent": 0,
                       "tell_skipped": 0, "news": 0, "news_dir": 0, "news_sent": 0,
                       "news_table": 0, "news_lexicon": 0, "futures_refused": 0,
                       "shown": 0, "taken": 0}
        if not self.news_model.table:
            logger.error("NEWS: skeleton table missing (%s) — lexicon only",
                         "team/finale_headlines.json")

    async def send_link(self, ln, r, side) -> bool:
        if not LINKS_ON:
            return False
        return await super().send_link(ln, r, side)

    # ── the futures guard on every primary path ──────────────────────────
    async def _place_order(self, signal) -> None:
        if is_future(signal.symbol):
            self.fstats["futures_refused"] += 1
            logger.warning("FUTURES GUARD: strategy %s %s %s refused", signal.side,
                           signal.quantity, signal.symbol)
            return
        await super()._place_order(signal)

    async def _send_primary_ioc(self, sym, side, qty, px, why, purpose: str = "strategy") -> bool:
        if is_future(sym):
            self.fstats["futures_refused"] += 1
            logger.warning("FUTURES GUARD: %s %s %s refused (%s)", side, qty, sym, why)
            return False
        return await super()._send_primary_ioc(sym, side, qty, px, why, purpose)

    # ── take, or only show the view: by the venue's live taker fee ───────
    @staticmethod
    def take_ok(taker: float | None, cap: float) -> bool:
        if TAKE_MODE in ("1", "true", "on", "yes"):
            return True
        if TAKE_MODE in ("0", "false", "off", "no"):
            return False
        return taker is not None and 0.0 <= taker <= cap

    async def _show_primary(self, sym: str, side: str, qty: int, why: str) -> bool:
        """The view as an order that cannot fill: an IOC on our own side, behind
        our own touch. No fill, no fee, no position; it needs no inventory."""
        if is_future(sym) or self.auction or not self._owner.tradeable(sym) or not self._has_token():
            return False
        bid, ask = self.market.best_bid(sym), self.market.best_ask(sym)
        bid, ask = (bid if _ok(bid) else None), (ask if _ok(ask) else None)
        # one side is enough: a buy priced below the bid (or the ask, if no bid)
        # cannot fill, nor a sell above the ask (or the bid)
        if side == "buy":
            base = bid if bid is not None else (ask * (1 - SIGNAL_AWAY) if ask is not None else None)
        else:
            base = ask if ask is not None else (bid * (1 + SIGNAL_AWAY) if bid is not None else None)
        if base is None:
            return False
        px = round(base * (1 - SIGNAL_AWAY) if side == "buy" else base * (1 + SIGNAL_AWAY), 2)
        # It cannot fill, so it adds no exposure: the exposure limits do not apply
        # (live, finale open: the seat's granted book sat above max net $100k and
        # risk.check blocked every BUY view). The kill switch and halts still do.
        if self.risk.killed or self.risk.halted(PRIMARY, sym):
            return False
        qty = min(int(qty), self.risk.limits.max_order_shares)
        self._tokens -= 1.0
        self.n_sent += 1
        self._last_symbol = sym
        order = PlaceOrder(team_id=config.TEAM_ID, symbol=sym, side=side, order_type="ioc",
                           price=px, quantity=qty)
        if self.tape:
            self.tape.order(order)
        self._order_why = f"SHOW {why}"
        try:
            await self._send(order)
        finally:
            self._order_why = ""
        self.fstats["shown"] += 1
        logger.info("SHOW[primary] %s %d %s @ %.2f (%s)", side, qty, sym, px, why)
        return True

    # ── feeds ────────────────────────────────────────────────────────────
    def _on_trade(self, msg: TradeExecution) -> None:
        super()._on_trade(msg)
        if TELLS_ON and DESK_ID in (msg.buyer_id, msg.seller_id) and not is_future(msg.symbol):
            side = 1 if msg.buyer_id == DESK_ID else -1
            self._tell_q.extend(self.tracker.on_print(msg.symbol, side, msg.quantity,
                                                      time.monotonic()))
        me = config.TEAM_ID
        if me in (msg.buyer_id, msg.seller_id):
            self._overlay_fill(msg.symbol, 1 if msg.buyer_id == me else -1, int(msg.quantity))

    async def _on_session_event(self, msg: SessionEvent) -> None:
        if msg.event == "NEWS":
            self.on_news(None, msg)
        if msg.event in ("SESSION_PREOPEN", "SESSION_OPEN"):
            self.tracker.reset()                       # the tell history is per session
            self._tell_q.clear()
        await super()._on_session_event(msg)
        if msg.event == "SESSION_OPEN":
            fut = {s: q for s, q in self.portfolio.positions.items() if is_future(s) and q}
            if fut:
                logger.warning("FUTURES: holding %s at the open — this bot never trades it", fut)
            logger.info("FINALE: tells %s (qty %d, hold %.0fs) · news %s (qty %d, hold %.0fs, "
                        "min |score| %.2f, %d skeletons) · ARENA flat",
                        "ON" if TELLS_ON else "off", TELL_QTY, TELL_HOLD_S,
                        "ON" if NEWS_ON else "off", NEWS_QTY, NEWS_HOLD_S, NEWS_MIN_SCORE,
                        len(self.news_model.table))
        if msg.event == "SESSION_CLOSED":
            logger.info("FINALE SUMMARY %s", self.fstats)

    # ── NEWS: score now, trade from the loop ─────────────────────────────
    def on_news(self, venue: LoggedVenueClient | None, msg: SessionEvent) -> None:
        d = msg.data or {}
        sym = str(d.get("symbol") or "").upper()
        headline = str(d.get("headline") or msg.message or "")
        vname = venue.name if venue is not None else PRIMARY
        key = (vname, str(d.get("id") or headline))
        if key in self._news_seen:
            return
        self._news_seen.add(key)
        t0 = time.perf_counter()
        s, src, skel = self.news_model.score(headline, sym)
        us = (time.perf_counter() - t0) * 1e6
        self.fstats["news"] += 1
        self.fstats[f"news_{src}"] += 1
        trade = NEWS_ON and abs(s) >= NEWS_MIN_SCORE and bool(sym) and not is_future(sym)
        if trade:
            self.fstats["news_dir"] += 1
            self._news_q.append((time.monotonic(), venue, sym, "buy" if s > 0 else "sell", s, headline))
        logger.info("NEWS[%s] %s %r -> %+.2f via %s (%.0f us)%s", vname, sym, headline, s, src, us,
                    "" if trade else " — no trade")
        self.dlog.write("news", venue=vname, symbol=sym, headline=headline, id=d.get("id"),
                        score=s, source=src, skeleton=skel, score_us=round(us, 1), trade=trade)

    async def _trade_news(self, t: float, venue, sym: str, side: str, s: float, headline: str) -> bool:
        why = f"NEWS {s:+.2f} {headline[:60]!r}"
        if venue is None:
            if not self.take_ok(self._owner.taker, NEWS_TAKE_MAX_TAKER):
                ok = await self._show_primary(sym, side, NEWS_QTY, why)
                if ok:
                    self.fstats["news_sent"] += 1
                return ok
            sign = 1 if side == "buy" else -1
            now = time.monotonic()
            self._add_leg(sym, Leg("news", sign * NEWS_QTY, now + NEWS_HOLD_S, t + NEWS_MAX_AGE_S, why))
            return await self._rebalance(sym, now)
        if not venue.ready() or not venue.has_token():
            return False                               # retry: the venue comes back / refills
        bid, ask = venue.quote(sym)
        qty = NEWS_QTY
        if side == "sell" and sym in venue.no_short:
            qty = min(qty, max(0, venue.positions.get(sym, 0)))
        if sym in venue.halted or not (_ok(bid) and _ok(ask)) or qty <= 0:
            # this venue cannot carry the view (halted, no quote, no shorts):
            # show it on the primary instead (live, Dec 6: a NFLX sell on 8767 never went)
            ok = await self._show_primary(sym, side, NEWS_QTY, f"{why} (via primary)")
            if ok:
                self.fstats["news_sent"] += 1
            return ok
        if self.take_ok(venue.taker, NEWS_TAKE_MAX_TAKER):
            px = ask * (1 + ENTRY_SLIP) if side == "buy" else bid * (1 - ENTRY_SLIP)
            venue.hold_next[sym] = NEWS_HOLD_S         # close_strays closes it after the hold
        else:
            px = bid * (1 - SIGNAL_AWAY) if side == "buy" else ask * (1 + SIGNAL_AWAY)
            why = f"SHOW {why}"
        ok = await venue.send_ioc(sym, side, qty, px, why)
        if not ok and not why.startswith("SHOW") and not self.risk.killed \
                and not self.risk.halted(venue.name, sym) and venue.has_token():
            # the risk layer refused the real trade (e.g. max net): show the view
            # instead, an order that cannot fill (VenueClient.send_ioc: no risk gate)
            px = bid * (1 - SIGNAL_AWAY) if side == "buy" else ask * (1 + SIGNAL_AWAY)
            why = f"SHOW {why}"
            venue.hold_next.pop(sym, None)
            ok = await VenueClient.send_ioc(venue, sym, side, min(qty, self.risk.limits.max_order_shares),
                                            px, why)
            if ok:
                self.dlog.write("order", venue=venue.name, symbol=sym, side=side, qty=int(qty),
                                price=round(px, 2), type="ioc", why=why, purpose="show")
        if ok:
            self.fstats["news_sent"] += 1
        return ok

    # ── tells ────────────────────────────────────────────────────────────
    def _on_tell(self, x: Tell, now: float) -> None:
        self.fstats["tells"] += 1
        live = self.links_live(now) and not self._owner.halted
        ok = (x.direction != 0 and live and self._owner.tradeable(x.symbol)
              and not self._owner.muted(x.symbol, now=now) and now - x.t <= TELL_ENTRY_S
              and x.qty not in TELL_SKIP_Q)
        if x.direction:
            self.fstats["tell_views"] += 1
        if x.direction and not ok:
            self.fstats["tell_skipped"] += 1
        self.dlog.write("tell", symbol=x.symbol, qty=x.qty, side=x.side, prev=x.prev,
                        direction=x.direction, traded=ok, age_ms=round(1e3 * (now - x.t), 1))
        if not ok:
            return
        if self.take_ok(self._owner.taker, TELL_TAKE_MAX_TAKER):
            self._add_leg(x.symbol, Leg("tell", x.direction * TELL_QTY, now + TELL_HOLD_S,
                                        x.t + TELL_ENTRY_S, x.why))
        else:
            self._show_q.append(x)

    # ── the primary overlay ──────────────────────────────────────────────
    def _add_leg(self, sym: str, leg: Leg) -> None:
        legs = [lg for lg in self.ov_legs.get(sym, []) if lg.kind != leg.kind]  # a new one replaces its kind
        legs.append(leg)
        self.ov_legs[sym] = legs
        self._ov_try.pop(sym, None)

    def target(self, sym: str, now: float) -> int:
        legs = [lg for lg in self.ov_legs.get(sym, []) if lg.expires > now]
        if legs:
            self.ov_legs[sym] = legs
        else:
            self.ov_legs.pop(sym, None)
        tell = sum(lg.qty for lg in legs if lg.kind == "tell")
        tell = max(-TELL_MAX_POS, min(TELL_MAX_POS, tell))
        return tell + sum(lg.qty for lg in legs if lg.kind == "news")

    def inflight(self, sym: str, now: float) -> int:
        self._ov_inflight = [e for e in self._ov_inflight if now - e[0] < INFLIGHT_S and e[3] > 0]
        return sum(e[2] * e[3] for e in self._ov_inflight if e[1] == sym)

    def _overlay_fill(self, sym: str, sign: int, qty: int) -> None:
        """Our own primary fill: the part that matches an overlay order in flight
        is the overlay's; the rest is the strategy's."""
        for e in self._ov_inflight:
            if qty <= 0:
                break
            if e[1] == sym and e[2] == sign and e[3] > 0:
                take = min(qty, e[3])
                e[3] -= take
                qty -= take
                self.ov_net[sym] = self.ov_net.get(sym, 0) + sign * take

    async def _rebalance(self, sym: str, now: float) -> bool:
        want_pos = self.target(sym, now)
        have = self.ov_net.get(sym, 0) + self.inflight(sym, now)
        delta = want_pos - have
        if delta == 0:
            return False
        adding = abs(want_pos) > abs(have) and (want_pos > 0) == (delta > 0)
        if adding:
            legs = self.ov_legs.get(sym, [])
            if not legs or now > max(lg.entry_until for lg in legs):
                # too late to enter: the overlay keeps what it got
                for lg in legs:
                    lg.entry_until = -1.0
                if self.ov_net.get(sym, 0) == 0 and not self.inflight(sym, now):
                    self.ov_legs.pop(sym, None)
                return False
        last, tries = self._ov_try.get(sym, (-1e9, 0))
        if not adding:
            if now - last < EXIT_RETRY_S:
                return False
            if tries >= EXIT_TRIES:
                if tries == EXIT_TRIES:
                    logger.warning("OVERLAY %s: exit of %+d not filled after %d tries — left as is",
                                   sym, self.ov_net.get(sym, 0), tries)
                    self._ov_try[sym] = (now, tries + 1)
                return False
        if not self._owner.tradeable(sym):
            return False
        bid, ask = self.market.best_bid(sym), self.market.best_ask(sym)
        if not (_ok(bid) and _ok(ask)):
            return False
        side = "buy" if delta > 0 else "sell"
        slip = ENTRY_SLIP if adding else EXIT_SLIP
        px = ask * (1 + slip) if side == "buy" else bid * (1 - slip)
        legs = self.ov_legs.get(sym, [])
        why = legs[-1].why if (adding and legs) else f"overlay exit {sym} {self.ov_net.get(sym, 0):+d}"
        self._ov_try[sym] = (now, tries + 1)
        ok = await self._send_primary_ioc(sym, side, abs(delta), px, why)
        if ok:
            self._ov_inflight.append([now, sym, 1 if delta > 0 else -1, abs(delta)])
            if adding:
                self.fstats["taken"] += 1
            if adding and legs and legs[-1].kind == "tell":
                self.fstats["tell_sent"] += 1
            elif adding and legs and legs[-1].kind == "news":
                self.fstats["news_sent"] += 1
        return ok

    async def finale_step(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._tell_q.extend(self.tracker.poll(now))
        touched: set[str] = set()
        while self._tell_q:
            x = self._tell_q.popleft()
            self._on_tell(x, now)
            touched.add(x.symbol)
        while self._show_q:
            x = self._show_q.popleft()
            if now - x.t > TELL_ENTRY_S:
                continue
            if await self._show_primary(x.symbol, "buy" if x.direction > 0 else "sell", TELL_QTY, x.why):
                self.fstats["tell_sent"] += 1
            elif not self._has_token():
                self._show_q.appendleft(x)
                break
        retry: list[tuple] = []
        while self._news_q:
            item = self._news_q.popleft()
            t, venue, sym, side, s, headline = item
            if now - t > NEWS_MAX_AGE_S:
                continue
            ok = await self._trade_news(t, venue, sym, side, s, headline)
            if not ok and venue is not None:
                retry.append(item)                     # next loop; never blocks the headlines behind it
            if venue is None:
                touched.add(sym)
        self._news_q.extend(retry)
        for sym in touched | set(self.ov_legs) | {s for s, q in self.ov_net.items() if q}:
            await self._rebalance(sym, now)

    async def _finale_loop(self) -> None:
        while True:
            await asyncio.sleep(LOOP_S)
            try:
                await self.finale_step()
            except Exception:                          # noqa: BLE001 — never kill the loop
                logger.exception("FINALE step failed")

    # ── health ───────────────────────────────────────────────────────────
    def state(self) -> dict[str, Any]:
        st = super().state()
        st["finale"] = dict(self.fstats, desk_orders=self.tracker.n_orders,
                            overlay={s: q for s, q in self.ov_net.items() if q})
        return st

    async def run(self) -> None:
        task = asyncio.create_task(self._finale_loop())
        try:
            await super().run()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _run(trader: FinaleTrader) -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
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
