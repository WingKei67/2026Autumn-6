"""
6 Rings — Week 2 AlgoArena Trader (non-blocking pipeline)

Design:
    on_tick() is a plain SYNCHRONOUS callback driven by the engine's event
    loop. It only reads precomputed state and returns fast. The slow work
    (scoring) runs in its own loop task, which offloads the CPU-heavy part to
    a thread with asyncio.to_thread so the loop is never blocked.

        on_tick (sync) --snapshot--> self._snapshot
                                          |
        _compute task (async) <-----------+
            to_thread(_score_all) --> self._scores --> on_tick reads it

    Connection drops are handled by the engine (TraderBot.run catches
    ConnectionClosed and reconnects); our worker task survives reconnects and
    is restarted if it ever dies.

Run:
    TEAM_ID=6_rings_trader_1 python -m team.trader
"""

from __future__ import annotations

import asyncio
import logging

from arena import Signal, Trader


logger = logging.getLogger(__name__)

SHORT_WINDOW = 5
LONG_WINDOW = 20
QUANTITY = 1
MAX_POSITION = 5          # max shares per symbol BOUGHT BY THIS BOT (long-only in W2)
COOLDOWN_TICKS = 5        # min ticks between orders
SCORE_INTERVAL_SEC = 1.0


def _score_all(snapshot: dict[str, list[float]]) -> dict[str, float]:
    """Momentum score per symbol: short MA minus long MA (CPU work, pure)."""
    scores: dict[str, float] = {}
    for symbol, prices in snapshot.items():
        if len(prices) < LONG_WINDOW:
            continue
        short = sum(prices[-SHORT_WINDOW:]) / SHORT_WINDOW
        long_ = sum(prices[-LONG_WINDOW:]) / LONG_WINDOW
        scores[symbol] = short - long_
    return scores


class MyTrader(Trader):
    """Momentum trader whose scoring runs beside, not inside, on_tick."""

    def __init__(self):
        super().__init__()
        self._snapshot: dict[str, list[float]] = {}
        self._scores: dict[str, float] = {}
        self._worker: asyncio.Task | None = None
        self._tick = 0
        self._last_order_tick = -COOLDOWN_TICKS
        # Holdings when we first saw each symbol (the session's starting grant).
        # The position cap limits only what we add on top of this.
        self._baseline: dict[str, int] = {}

    # ── hook: must stay synchronous and return fast ─────────────────────

    def on_tick(self, market, portfolio) -> Signal | None:
        self._tick += 1
        self._ensure_worker()

        symbols = market.symbols()
        if not symbols:
            return None

        # Hand the worker fresh data (cheap copy; no computation here).
        self._snapshot = {s: list(market.prices(s)) for s in symbols}
        for s in symbols:
            self._baseline.setdefault(s, portfolio.positions.get(s, 0))

        if self._tick - self._last_order_tick < COOLDOWN_TICKS:
            return None

        scores = self._scores  # replaced atomically by the worker
        for symbol in symbols:
            if scores.get(symbol, 0.0) <= 0:
                continue
            ask = market.best_ask(symbol)
            if ask is None or ask <= 0:
                continue
            bought = portfolio.positions.get(symbol, 0) - self._baseline[symbol]
            if bought >= MAX_POSITION:
                continue
            if not portfolio.can_buy(symbol, QUANTITY, ask):
                continue

            self._last_order_tick = self._tick
            logger.info("BUY %d %s @ %.2f (score %.4f)",
                        QUANTITY, symbol, ask, scores[symbol])
            return Signal(symbol=symbol, side="buy",
                          quantity=QUANTITY, price=ask)
        return None

    # ── background pipeline stage ───────────────────────────────────────

    def _ensure_worker(self) -> None:
        """Start (or restart) the scoring task on the running loop."""
        if self._worker is not None and not self._worker.done():
            return
        try:
            self._worker = asyncio.get_running_loop().create_task(
                self._compute())
        except RuntimeError:
            # No running loop (offline sim via as_signal_fn): score inline.
            self._scores = _score_all(self._snapshot)

    async def _compute(self) -> None:
        while True:
            try:
                snapshot = self._snapshot
                self._scores = await asyncio.to_thread(_score_all, snapshot)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("scoring failed — keeping previous scores")
            await asyncio.sleep(SCORE_INTERVAL_SEC)

    # ── other hooks ─────────────────────────────────────────────────────

    def on_fill(self, side: str, symbol: str, quantity: int,
                price: float) -> None:
        logger.info("ORDER FILLED: %s %d %s @ %.2f",
                    side.upper(), quantity, symbol, price)


if __name__ == "__main__":
    MyTrader().run()
