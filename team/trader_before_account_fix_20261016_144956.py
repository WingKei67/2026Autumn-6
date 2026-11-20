"""6 Rings — daily trend trader with volatility and drawdown controls."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque
from statistics import stdev

from arena import Signal, Trader
from arena.trader import _AdaptedTraderBot
from shared.messages import (
    BookSnapshot,
    ErrorMsg,
    Leaderboard,
    OrderAck,
    PlaceOrder,
    PortfolioUpdate,
    SessionEvent,
    TradeExecution,
    parse_message,
)
from websockets.exceptions import ConnectionClosedError
import trader.config as config


logger = logging.getLogger(__name__)

SYMBOLS = ("NVDA", "TSLA")

# Sample the latest observed price at most once per second.
# These are observation counts; gaps are not filled with invented data.
SAMPLE_SECONDS = 1.0
SHORT_WINDOW = 10
LONG_WINDOW = 40
VOL_WINDOW = 30

# Fractions of total account equity.
MAX_SYMBOL_WEIGHT = 0.05
MAX_GROSS_WEIGHT = 0.20

# Sizing reference for approximately one-second sampled returns.
# This is NOT an annualized or guaranteed portfolio volatility target.
VOL_REFERENCE = 0.0005
VOL_FLOOR = 0.0001

MAX_ORDER_QUANTITY = 5
MAX_ENTRY_ORDERS = 30

ORDER_COOLDOWN = 5.0
MIN_SEND_INTERVAL = 1.0
ORDER_RESYNC_SECONDS = 3.0
EVENT_PRIORITY_SECONDS = 10.0

EDGE_BUFFER = 0.001
EXIT_TREND = -0.001

TAKE_PROFIT = 0.025
STOP_LOSS = 0.015

PAUSE_DRAWDOWN = 0.01
REDUCE_DRAWDOWN = 0.02

# Conservative stop after repeated server errors.
MAX_SERVER_ERRORS = 5


def valid_price(value):
    return (
        isinstance(value, (int, float))
        and math.isfinite(value)
        and value > 0
    )


class MyTrader(Trader):
    def __init__(self):
        super().__init__()

        self._history = {
            symbol: deque(maxlen=200)
            for symbol in SYMBOLS
        }
        self._last_sample = {}
        self._last_order = {}
        self._reference = {}
        self._urgent_until = {}

        self._peak_equity = None
        self._entry_orders = 0
        self._taker_fee = 0.0015
        self._cursor = 0

    def on_event(self, event, message, data):
        if event == "FEE_SCHEDULE":
            try:
                fee = float(data["taker"])
                if math.isfinite(fee) and fee >= 0:
                    self._taker_fee = fee
            except (KeyError, TypeError, ValueError):
                pass
            return

        if event not in {"SHOCK", "CALENDAR_EVENT"}:
            return

        affected = data.get("affected") or (
            [data["symbol"]]
            if data.get("symbol")
            else []
        )

        for symbol in affected:
            if symbol in SYMBOLS:
                self._urgent_until[symbol] = (
                    time.monotonic()
                    + EVENT_PRIORITY_SECONDS
                )
                logger.info(
                    "EVENT: prioritise %s — %s",
                    symbol,
                    message,
                )

    def _sample(self, market, now):
        for symbol in SYMBOLS:
            mid = market.mid_price(symbol)
            if not valid_price(mid):
                continue

            last = self._last_sample.get(
                symbol, -math.inf
            )

            if now - last >= SAMPLE_SECONDS:
                self._history[symbol].append(mid)
                self._last_sample[symbol] = now

    def _account(self, market, portfolio):
        """Value all holdings, including symbols we do not actively trade."""
        equity = float(portfolio.cash)
        gross = 0.0

        for symbol, quantity in portfolio.positions.items():
            if not quantity:
                continue

            mid = market.mid_price(symbol)
            if not valid_price(mid):
                # Do not make allocation decisions using incomplete marks.
                return None

            value = quantity * mid
            equity += value
            gross += abs(value)

        if not math.isfinite(equity) or equity <= 0:
            return None

        return equity, gross

    def _target_quantity(self, symbol, equity, mid):
        history = list(self._history[symbol])

        returns = [
            history[i] / history[i - 1] - 1.0
            for i in range(1, len(history))
        ][-VOL_WINDOW:]

        sigma = (
            stdev(returns)
            if len(returns) >= 2
            else VOL_FLOOR
        )

        scale = min(
            1.0,
            VOL_REFERENCE / max(sigma, VOL_FLOOR),
        )

        budget = (
            equity * MAX_SYMBOL_WEIGHT * scale
        )

        return max(
            0, math.floor(budget / mid)
        )

    def on_tick(self, market, portfolio):
        now = time.monotonic()
        self._sample(market, now)

        account = self._account(market, portfolio)
        if account is None:
            return None

        equity, gross = account

        if self._peak_equity is None:
            self._peak_equity = equity

        self._peak_equity = max(
            self._peak_equity, equity
        )

        drawdown = max(
            0.0,
            1.0 - equity / self._peak_equity,
        )

        # Rotate ordinary priority to avoid always choosing NVDA first.
        ordered = list(SYMBOLS)
        ordered = (
            ordered[self._cursor:]
            + ordered[:self._cursor]
        )
        self._cursor = (
            self._cursor + 1
        ) % len(SYMBOLS)

        # A recent event moves the affected symbol to the front.
        ordered.sort(
            key=lambda symbol: (
                now >= self._urgent_until.get(symbol, 0.0)
            )
        )

        for symbol in ordered:
            bid = market.best_bid(symbol)
            ask = market.best_ask(symbol)

            if not valid_price(bid):
                continue
            if not valid_price(ask):
                continue
            if ask < bid:
                continue

            mid = (bid + ask) / 2.0
            position = int(
                portfolio.positions.get(symbol, 0)
            )

            if position > 0:
                # Starting holdings use the first observed mid as a
                # reference, not their historical accounting cost.
                self._reference.setdefault(symbol, mid)
            else:
                self._reference.pop(symbol, None)

            history = list(self._history[symbol])
            trend = None
            target = None

            if len(history) >= LONG_WINDOW:
                short_ma = (
                    sum(history[-SHORT_WINDOW:])
                    / SHORT_WINDOW
                )
                long_ma = (
                    sum(history[-LONG_WINDOW:])
                    / LONG_WINDOW
                )

                trend = short_ma / long_ma - 1.0
                target = self._target_quantity(
                    symbol, equity, mid
                )

            # Exits have priority over all entry restrictions.
            reason = None

            if position > 0:
                reference = self._reference[symbol]
                pnl_fraction = bid / reference - 1.0

                if drawdown >= REDUCE_DRAWDOWN:
                    reason = "account drawdown"
                elif pnl_fraction <= -STOP_LOSS:
                    reason = "stop loss"
                elif pnl_fraction >= TAKE_PROFIT:
                    reason = "take profit"
                elif (
                    trend is not None
                    and trend <= EXIT_TREND
                ):
                    reason = "trend weakened"
                elif (
                    target is not None
                    and position > target
                ):
                    reason = "volatility/weight limit"

            if reason:
                quantity = min(
                    MAX_ORDER_QUANTITY,
                    position,
                )

                if reason == "volatility/weight limit":
                    quantity = min(
                        quantity,
                        position - target,
                    )

                if (
                    quantity > 0
                    and portfolio.can_sell(
                        symbol, quantity
                    )
                ):
                    logger.info(
                        "SELL SIGNAL %s qty=%d "
                        "reason=%s DD=%.2f%%",
                        symbol,
                        quantity,
                        reason,
                        drawdown * 100,
                    )

                    return Signal(
                        symbol=symbol,
                        side="sell",
                        quantity=quantity,
                        price=bid,
                    )

            # Entry checks.
            if trend is None:
                continue

            if drawdown >= PAUSE_DRAWDOWN:
                continue

            if self._entry_orders >= MAX_ENTRY_ORDERS:
                continue

            if position >= target:
                continue

            urgent = (
                now < self._urgent_until.get(symbol, 0.0)
            )

            if (
                not urgent
                and now
                - self._last_order.get(symbol, -math.inf)
                < ORDER_COOLDOWN
            ):
                continue

            # A trend-strength filter, not a forecast of future profit.
            estimated_cost = (
                2 * self._taker_fee
                + (ask - bid) / mid
                + EDGE_BUFFER
            )

            if trend <= estimated_cost:
                continue

            unit_cost = ask * (
                1 + self._taker_fee + EDGE_BUFFER
            )

            cash_quantity = math.floor(
                max(0.0, portfolio.cash)
                / unit_cost
            )

            gross_quantity = math.floor(
                max(
                    0.0,
                    equity * MAX_GROSS_WEIGHT - gross,
                ) / ask
            )

            quantity = min(
                MAX_ORDER_QUANTITY,
                max(0, target - position),
                cash_quantity,
                gross_quantity,
            )

            if (
                quantity > 0
                and portfolio.can_buy(
                    symbol, quantity, ask
                )
            ):
                logger.info(
                    "BUY SIGNAL %s qty=%d "
                    "trend=%.3f%% target=%d",
                    symbol,
                    quantity,
                    trend * 100,
                    target,
                )

                return Signal(
                    symbol=symbol,
                    side="buy",
                    quantity=quantity,
                    price=ask,
                )

        return None

    def order_sent(self, signal):
        self._last_order[signal.symbol] = (
            time.monotonic()
        )

        if signal.side == "buy":
            self._entry_orders += 1

    def on_fill(self, side, symbol, quantity, price):
        if side == "buy":
            # Latest buy-fill reference, not weighted-average cost.
            self._reference[symbol] = price

        logger.info(
            "FILLED %s %d %s @ %.4f",
            side.upper(),
            quantity,
            symbol,
            price,
        )

    def run(self):
        logging.basicConfig(
            level=logging.INFO,
            format=(
                "%(asctime)s %(levelname)-7s %(message)s"
            ),
            datefmt="%H:%M:%S",
        )

        asyncio.run(ExecutionBot(self).run())


class ExecutionBot(_AdaptedTraderBot):
    """Serial IOC orders; resync the portfolio after uncertain outcomes."""

    def __init__(self, owner):
        super().__init__(owner)

        self._portfolio_ready = False
        self._pending_order = None
        self._last_send = -math.inf
        self._reject_count = 0

    async def _on_session_event(self, msg):
        await super()._on_session_event(msg)

        if msg.event == "SESSION_PREOPEN":
            # Our orders are IOC, so wait for continuous trading.
            self._session_open = False

    async def _place_order(self, signal):
        # The inherited trading loop performs its risk check first.
        if not self._portfolio_ready:
            return

        if self._pending_order is not None:
            return

        if self._reject_count >= MAX_SERVER_ERRORS:
            return

        now = time.monotonic()

        if now - self._last_send < MIN_SEND_INTERVAL:
            return

        self._pending_order = {
            "sent": now,
            "ack": False,
            "symbol": signal.symbol,
            "side": signal.side,
            "quantity": signal.quantity,
            "filled": 0,
        }

        self._last_send = now

        await self._send(
            PlaceOrder(
                team_id=config.TEAM_ID,
                symbol=signal.symbol,
                side=signal.side,
                order_type="ioc",
                price=signal.price,
                quantity=signal.quantity,
            )
        )

        self._owner.order_sent(signal)

        logger.info(
            "SENT IOC %s %d %s @ %.4f",
            signal.side.upper(),
            signal.quantity,
            signal.symbol,
            signal.price,
        )

    async def _watch_order(self, ws):
        while True:
            await asyncio.sleep(0.25)

            pending = self._pending_order
            if pending is None:
                continue

            age = time.monotonic() - pending["sent"]

            if age >= ORDER_RESYNC_SECONDS:
                logger.warning(
                    "IOC needs account resync: "
                    "ack=%s filled=%s/%s. Reconnecting.",
                    pending["ack"],
                    pending["filled"],
                    pending["quantity"],
                )

                self._portfolio_ready = False
                await ws.close()
                return

    async def listen(self):
        # No new orders until the new connection supplies account state.
        self._portfolio_ready = False
        ws = self._ws
        watchdog = asyncio.create_task(
            self._watch_order(ws)
        )

        try:
            async for raw in ws:
                try:
                    msg = parse_message(
                        json.loads(raw)
                    )
                except (KeyError, ValueError):
                    logger.warning(
                        "Unrecognised exchange message"
                    )
                    continue

                if isinstance(msg, BookSnapshot):
                    self.market.update_book(msg)

                elif isinstance(msg, TradeExecution):
                    self.market.update_trade(msg)

                    pending = self._pending_order

                    if (
                        pending is not None
                        and pending["ack"]
                        and msg.symbol == pending["symbol"]
                    ):
                        ours = (
                            pending["side"] == "buy"
                            and msg.buyer_id == config.TEAM_ID
                        ) or (
                            pending["side"] == "sell"
                            and msg.seller_id == config.TEAM_ID
                        )

                        if ours:
                            pending["filled"] += (
                                msg.quantity
                            )

                    self._on_trade(msg)

                elif isinstance(msg, PortfolioUpdate):
                    self.portfolio.apply_server_update(msg)

                    if not self._portfolio_ready:
                        self._pending_order = None
                        self._portfolio_ready = True
                        logger.info(
                            "Portfolio synchronised"
                        )

                    else:
                        pending = self._pending_order

                        if (
                            pending is not None
                            and pending["ack"]
                            and pending["filled"]
                            >= pending["quantity"]
                        ):
                            self._pending_order = None

                elif isinstance(msg, OrderAck):
                    pending = self._pending_order

                    if (
                        pending is not None
                        and msg.symbol == pending["symbol"]
                        and msg.side == pending["side"]
                    ):
                        pending["ack"] = True

                    logger.info(
                        "ACK %s %s qty=%s",
                        msg.symbol,
                        msg.side,
                        msg.quantity,
                    )

                elif isinstance(msg, ErrorMsg):
                    self._reject_count += 1

                    logger.warning(
                        "Exchange error [%s]: %s "
                        "(server errors %d/%d)",
                        msg.code,
                        msg.message,
                        self._reject_count,
                        MAX_SERVER_ERRORS,
                    )

                    if (
                        self._reject_count
                        >= MAX_SERVER_ERRORS
                    ):
                        logger.error(
                            "Order entry paused after repeated "
                            "server errors. Inspect the logs."
                        )

                    self._portfolio_ready = False
                    await ws.close()
                    break

                elif isinstance(msg, SessionEvent):
                    await self._on_session_event(msg)

                elif isinstance(msg, Leaderboard):
                    self._on_leaderboard(msg)

            # The inherited runner must reconnect on ConnectionClosed.
            raise ConnectionClosedError(None, None)

        finally:
            self._portfolio_ready = False
            watchdog.cancel()

            try:
                await watchdog
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    MyTrader().run()