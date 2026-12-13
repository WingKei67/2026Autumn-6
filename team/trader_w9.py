"""Week 9 trader — week 8's bot (multi-venue routing, lead-lag links, event
trades on cheap venues) behind the Phase 3 risk layer, team/risk.py.

Nothing in the strategy changes. What changes is the path to the wire: every
order now asks `RiskManager.check()` first, on every venue:

    W7Bot._place_order        primary strategy orders (events, flashes, heartbeat)
    W8Bot._send_primary_ioc   lead-lag link orders routed to the primary
    VenueClient.send_ioc      every secondary-venue order (links, event trades,
                              stray closes)
    Week8Trader.on_ipo        the IPO indication

and the risk layer sees every feed: quotes (primary snapshots and each venue's
book), session events (the primary through the `on_event` hook, the venues
through their own handler), fills, rejects, connects and drops.

A `_risk_loop` task runs `RiskManager.tick()` twice a second (kill / reset
files, connectivity, session and position stops) and sends the flatten orders
it asks for. A status line is logged every minute.

Human kill switch, mid-session (see RISK.md):
    touch sessions/KILL_<team>                  stop all new orders
    echo flatten > sessions/KILL_<team>         ... and flatten what our fills opened
    rm sessions/KILL_<team>                     lift a manual kill
    touch sessions/RESET_<team>                 lift an automatic kill (loss / error rate)
    kill -USR1 <pid> / kill -USR2 <pid>         the same, by signal

Run:  TEAM_ID=<seat id> PYTHONPATH=engine:. python -m team.trader_w9
      (every week-8 knob still applies; RISK_<FIELD>=<value> overrides a limit)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
from pathlib import Path
from typing import Mapping

from team.trader_w8 import (                 # first: w7 sets TICK_INTERVAL before trader.config loads
    VenueClient,
    W8Bot,
    Week8Trader,
    discover_ports,
    venue_url,
)

from shared.messages import BookSnapshot, ErrorMsg, SessionEvent, TradeExecution
from trader import config

from team.risk import PRIMARY, RiskLimits, RiskManager

logger = logging.getLogger("team.trader_w9")

RISK_TICK_S = 0.5
RISK_STATUS_S = 60.0


def _risk_dir() -> Path:
    return Path(os.environ.get("RISK_DIR", "sessions"))


# ── the strategy: week 8, with the risk layer on its hook ──────────────────
class Week9Trader(Week8Trader):
    """Week 8's strategy. Owns the RiskManager, so the SDK's `on_event` hook
    feeds it (halts, LULD band, shocks) before the strategy reacts."""

    def __init__(self, limits: RiskLimits | None = None) -> None:
        super().__init__()
        team = config.TEAM_ID or "local"
        self.risk = RiskManager(limits or RiskLimits.from_env(), team_id=team,
                                kill_file=_risk_dir() / f"KILL_{team}",
                                reset_file=_risk_dir() / f"RESET_{team}")

    def on_event(self, event: str, message: str, data: dict) -> None:
        """Halts, resumes, LULD bands, shocks and block boundaries reach the risk
        layer first; then week 8 (link mutes) and week 7 (plans, halts) run."""
        self.risk.on_event(PRIMARY, event, data)
        super().on_event(event, message, data)

    def on_ipo(self, symbol, lo, hi, shares, data):
        wish = super().on_ipo(symbol, lo, hi, shares, data)
        if not wish:
            return wish
        qty, px = wish
        d = self.risk.check(PRIMARY, symbol, "buy", int(qty), float(px),
                            {PRIMARY: dict(self._last_pos)}, purpose="ipo")
        if not d.ok:
            logger.warning("IPO %s: no indication (%s)", symbol, d.reason)
            return None
        return d.qty, px


# ── a secondary venue, risk-gated ───────────────────────────────────────────
class _QuoteBook(dict):
    """VenueClient.books, also handing every top-of-book update to the risk layer."""

    def __init__(self, venue: "RiskVenueClient") -> None:
        super().__init__()
        self._venue = venue

    def __setitem__(self, symbol, quote) -> None:
        super().__setitem__(symbol, quote)
        self._venue.bot.risk.on_quote(self._venue.name, symbol, quote[0], quote[1])


class RiskVenueClient(VenueClient):
    """Week 8's venue client; every order passes RiskManager.check() first."""

    def __init__(self, url: str, bot: "W9Bot") -> None:
        super().__init__(url, bot)
        self.books = _QuoteBook(self)

    async def send_ioc(self, sym: str, side: str, qty: int, px: float, why: str,
                       purpose: str = "strategy") -> bool:
        risk = self.bot.risk
        bid, ask = self.quote(sym)
        d = risk.check(self.name, sym, side, int(qty), float(px), self.bot.positions(),
                       bid=bid, ask=ask, purpose=purpose)
        if not d.ok:
            return False
        ok = await super().send_ioc(sym, side, d.qty, px,
                                    why + (f" [risk: {d.reason}]" if d.reason else ""))
        if ok:
            risk.on_order_sent(self.name, sym, side, d.qty, px)
        return ok

    async def listen(self) -> None:
        self.bot.risk.on_connect(self.name)
        try:
            await super().listen()
        finally:
            self.bot.risk.on_disconnect(self.name)

    def _on_event(self, msg: SessionEvent) -> None:
        self.bot.risk.on_event(self.name, msg.event, msg.data or {})
        super()._on_event(msg)

    def _on_fill(self, msg: TradeExecution) -> None:
        super()._on_fill(msg)
        me = config.TEAM_ID
        side = "buy" if msg.buyer_id == me else "sell"
        fee = msg.fee if msg.taker_id == me else -msg.maker_rebate
        self.bot.risk.on_fill(self.name, msg.symbol, side, msg.quantity, msg.price, fee)

    def _on_reject(self, msg: ErrorMsg) -> None:
        self.bot.risk.on_reject(self.name, msg.code, msg.message or "", self._last_symbol)
        super()._on_reject(msg)


# ── the plumbing ────────────────────────────────────────────────────────────
class W9Bot(W8Bot):
    def __init__(self, owner: Week9Trader, venue_urls: list[str] | None = None,
                 links=None) -> None:
        super().__init__(owner, venue_urls, links)
        self.risk: RiskManager = owner.risk
        self.venues = [RiskVenueClient(v.url, self) for v in self.venues]
        self._risk_status_t = time.monotonic()

    def positions(self) -> dict[str, Mapping[str, int]]:
        """Every account of this seat: the primary and each venue (grants included)."""
        out: dict[str, Mapping[str, int]] = {PRIMARY: dict(self.portfolio.positions)}
        for v in self.venues:
            out[v.name] = dict(v.positions)
        return out

    def _primary_quote(self, sym: str):
        return self.market.best_bid(sym), self.market.best_ask(sym)

    # ── the primary's order paths ─────────────────────────────────────────
    async def _place_order(self, signal) -> None:
        """Week 7's strategy orders: the risk check, then W7Bot's own caps."""
        bid, ask = self._primary_quote(signal.symbol)
        d = self.risk.check(PRIMARY, signal.symbol, signal.side, int(signal.quantity),
                            float(signal.price), self.positions(), bid=bid, ask=ask)
        if not d.ok:
            return
        if d.qty < int(signal.quantity):
            signal = signal.model_copy(update={"quantity": d.qty})
        before = self.n_sent
        await super()._place_order(signal)
        if self.n_sent > before:
            sent = self._pending.get((signal.symbol, signal.side)) or [[0, d.qty]]
            self.risk.on_order_sent(PRIMARY, signal.symbol, signal.side, int(sent[-1][1]),
                                    float(signal.price))

    async def _send_primary_ioc(self, sym, side, qty, px, why, purpose: str = "strategy") -> bool:
        bid, ask = self._primary_quote(sym)
        d = self.risk.check(PRIMARY, sym, side, int(qty), float(px), self.positions(),
                            bid=bid, ask=ask, purpose=purpose)
        if not d.ok:
            return False
        ok = await super()._send_primary_ioc(sym, side, d.qty, px,
                                             why + (f" [risk: {d.reason}]" if d.reason else ""))
        if ok:
            self.risk.on_order_sent(PRIMARY, sym, side, d.qty, px)
        return ok

    # ── feeds ─────────────────────────────────────────────────────────────
    def _on_primary_snapshot(self, snap: BookSnapshot) -> None:
        bid = snap.bids[0][0] if snap.bids else None
        ask = snap.asks[0][0] if snap.asks else None
        self.risk.on_quote(PRIMARY, snap.symbol, bid, ask, snap.ref_price)
        super()._on_primary_snapshot(snap)

    def _on_trade(self, msg: TradeExecution) -> None:
        super()._on_trade(msg)
        me = config.TEAM_ID
        if me not in (msg.buyer_id, msg.seller_id):
            return
        side = "buy" if msg.buyer_id == me else "sell"
        fee = (msg.fee if msg.taker_id == me
               else -msg.maker_rebate if msg.maker_id == me else 0.0)
        self.risk.on_fill(PRIMARY, msg.symbol, side, msg.quantity, msg.price, fee)

    def _on_reject(self, msg: ErrorMsg) -> None:
        self.risk.on_reject(PRIMARY, msg.code, msg.message or "", self._last_symbol)
        super()._on_reject(msg)

    async def _on_session_event(self, msg: SessionEvent) -> None:
        # the SDK does not pass SESSION_OPEN / SESSION_CLOSED to Trader.on_event
        if msg.event in ("SESSION_OPEN", "SESSION_CLOSED"):
            self.risk.on_event(PRIMARY, msg.event, msg.data or {})
        await super()._on_session_event(msg)
        if msg.event == "SESSION_CLOSED":
            logger.info("RISK SUMMARY %s", self.risk.status_line())

    async def listen(self) -> None:
        self.risk.on_connect(PRIMARY)
        try:
            await super().listen()
        finally:
            self.risk.on_disconnect(PRIMARY)

    # ── the risk loop ─────────────────────────────────────────────────────
    async def risk_step(self) -> int:
        """One pass: learn the start net worth, run the checks, send the
        flatten orders. Returns the number of flatten orders sent."""
        owner = self._owner
        if not self.risk.start_nw_known and owner.books_ready and owner._start_nw > 0:
            self.risk.set_start_nw(owner._start_nw)
        self.risk.tick()
        sent = 0
        for o in self.risk.flatten_orders():
            why = f"RISK FLATTEN: {o.why}"
            if o.venue == PRIMARY:
                ok = await self._send_primary_ioc(o.symbol, o.side, o.qty, o.price, why,
                                                  purpose="flatten")
            else:
                v = next((v for v in self.venues if v.name == o.venue), None)
                ok = bool(v) and await v.send_ioc(o.symbol, o.side, o.qty, o.price, why,
                                                  purpose="flatten")
            sent += bool(ok)
        if time.monotonic() - self._risk_status_t >= RISK_STATUS_S:
            self._risk_status_t = time.monotonic()
            logger.info("RISK STATUS %s", self.risk.status_line())
        return sent

    async def _risk_loop(self) -> None:
        while True:
            try:
                await self.risk_step()
            except Exception:                            # noqa: BLE001 — the guard must not die
                logger.exception("RISK loop error")
            await asyncio.sleep(RISK_TICK_S)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(signal.SIGUSR1, lambda: self.risk.kill(
                "human: SIGUSR1", source="human"))
            loop.add_signal_handler(signal.SIGUSR2, lambda: self.risk.reset("human: SIGUSR2"))
        lim = self.risk.limits
        logger.info("RISK limits: %d sh / $%s per symbol, gross $%s / %d sh, net $%s, order <= %d · "
                    "stops: position %.0f%%, session soft %.1f%% / hard %.1f%% · kill file %s",
                    lim.max_pos_shares, f"{lim.max_pos_usd:,.0f}", f"{lim.max_gross_usd:,.0f}",
                    lim.max_gross_shares, f"{lim.max_net_usd:,.0f}", lim.max_order_shares,
                    100 * lim.pos_stop_pct, 100 * lim.session_soft_stop, 100 * lim.session_hard_stop,
                    self.risk.kill_file)
        task = asyncio.create_task(self._risk_loop())
        try:
            await super().run()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _run(trader: Week9Trader) -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    raw = os.environ.get("W8_VENUES", "").strip()
    primary = config.EXCHANGE_URL
    ports = [p for p in raw.split(",") if p.strip()] if raw else discover_ports(primary)
    urls = [venue_url(p, primary) for p in ports]
    urls = [u for u in urls if u.rstrip("/") != primary.rstrip("/")]
    asyncio.run(W9Bot(trader, urls).run())


if __name__ == "__main__":
    try:
        _run(Week9Trader())
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")
