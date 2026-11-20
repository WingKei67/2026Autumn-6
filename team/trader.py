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

SYMBOLS = (
    "NVDA", "TSLA", "AAPL", "MSFT", "AMZN",
    "GOOGL", "META", "NFLX", "AMD", "INTC",
)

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
    """Serial IOC execution with a separate, risk-reducing event response."""

    def __init__(self, owner):
        super().__init__(owner)
        self._portfolio_ready = False
        self._pending_order = None
        self._last_send = -math.inf
        self._reject_count = 0
        self._responses = deque()
        self._seen_events = {}
        self._server_tick = None
        self._completed_responses = 0
        self._started_at = time.monotonic()
        self._connected_seconds = 0.0

    def _enqueue_response(self, event, message, data):
        if event not in {"SHOCK", "CALENDAR_EVENT"}:
            return
        # Never fabricate a cancel for a nonexistent IOC remainder.
        key = json.dumps([event, message, data], sort_keys=True, default=str)
        if key in self._seen_events:
            return
        self._seen_events[key] = None
        if len(self._seen_events) > 256:
            del self._seen_events[next(iter(self._seen_events))]
        affected = data.get("affected") or (
            [data["symbol"]] if data.get("symbol") else []
        ) or list((data.get("prices") or {}).keys())
        if isinstance(affected, str):
            affected = [affected]
        prices = data.get("prices") or {}
        item = dict(event=event, symbols=list(affected), prices=prices,
                    received=time.monotonic(), tick=self._server_tick,
                    sent=False, warned=None)
        self._responses.append(item)
        logger.info("RESPONSE REQUIRED %s symbols=%s observed_tick=%s",
                    event, affected, self._server_tick)

    def _response_signal(self, item):
        """Reduce one existing share first; otherwise make a bounded entry."""
        positions = self.portfolio.positions
        affected = item["symbols"]

        # Bullish shock target above the market: buy one share first.
        for symbol in affected:
            target = (item.get("prices") or {}).get(symbol)
            bid, ask = self.market.best_bid(symbol), self.market.best_ask(symbol)
            if not (valid_price(target) and valid_price(bid) and valid_price(ask)):
                continue
            if target > (bid + ask) / 2.0 and positions.get(symbol, 0) >= 0:
                signal = self._entry_signal(symbol, bid, ask)
                if signal is not None:
                    return signal
        held = [s for s, q in positions.items() if q > 0]
        # An affected position comes first; otherwise trim portfolio risk.
        held.sort(key=lambda s: s not in affected)
        for symbol in held:
            bid = self.market.best_bid(symbol)
            if valid_price(bid) and self.portfolio.can_sell(symbol, 1):
                return Signal(symbol=symbol, side="sell", quantity=1, price=bid)

        # Cash-only accounts still need a valid, affordable order.
        return self._entry_signal_any(affected)

    def _entry_signal(self, symbol, bid, ask):
        account = self._owner._account(self.market, self.portfolio)
        if account is None:
            return None
        equity, gross = account
        peak = self._owner._peak_equity
        if peak and 1 - equity / peak >= PAUSE_DRAWDOWN:
            return None
        if self._owner._entry_orders >= MAX_ENTRY_ORDERS:
            return None
        position = self.portfolio.positions.get(symbol, 0)
        if (position + 1) * ask > equity * MAX_SYMBOL_WEIGHT:
            return None
        if gross + ask > equity * MAX_GROSS_WEIGHT:
            return None
        cost = ask * (1 + self._owner._taker_fee + EDGE_BUFFER)
        if self.portfolio.cash < cost or not self.portfolio.can_buy(symbol, 1, ask):
            return None
        return Signal(symbol=symbol, side="buy", quantity=1, price=ask)

    def _entry_signal_any(self, affected):
        positions = self.portfolio.positions
        account = self._owner._account(self.market, self.portfolio)
        if account is None:
            return None
        equity, gross = account
        peak = self._owner._peak_equity
        if peak and 1 - equity / peak >= PAUSE_DRAWDOWN:
            return None
        if self._owner._entry_orders >= MAX_ENTRY_ORDERS:
            return None
        candidates = affected or list(SYMBOLS)
        for symbol in candidates:
            bid, ask = self.market.best_bid(symbol), self.market.best_ask(symbol)
            if not valid_price(bid) or not valid_price(ask) or ask < bid:
                continue
            position = positions.get(symbol, 0)
            if position < 0:
                continue
            if (position + 1) * ask > equity * MAX_SYMBOL_WEIGHT:
                continue
            if gross + ask > equity * MAX_GROSS_WEIGHT:
                continue
            cost = ask * (1 + self._owner._taker_fee + EDGE_BUFFER)
            if self.portfolio.cash < cost:
                continue
            if self.portfolio.can_buy(symbol, 1, ask):
                return Signal(symbol=symbol, side="buy", quantity=1, price=ask)
        return None

    def _read_account(self, entry):
        if "cash" not in entry or "positions" not in entry:
            return None
        try:
            snapshot = PortfolioUpdate(**entry)
            if not math.isfinite(snapshot.cash):
                return None
            return snapshot
        except (TypeError, ValueError):
            logger.exception("Invalid leaderboard account")
            return None

    def _on_leaderboard(self, msg):
        super()._on_leaderboard(msg)
        self._server_tick = msg.tick
        for entry in msg.traders:
            if entry.get("team_id") != config.TEAM_ID:
                continue
            snapshot = self._read_account(entry)
            if snapshot is None:
                return
            pending = self._pending_order
            if not self._portfolio_ready:
                self.portfolio.apply_server_update(snapshot)
                self._pending_order = None
                self._portfolio_ready = True
                logger.info("Portfolio synchronised from leaderboard")
                return
            if pending is None:
                self.portfolio.apply_server_update(snapshot)
                return

            # No-fill/partial IOC orders have no terminal acknowledgement.
            # Require two distinct, matching account broadcasts after a quiet
            # settlement window instead of disconnecting after every no-fill.
            now = time.monotonic()
            if (not pending["ack"] or now - pending["sent"] < 3.0 or
                    now - pending["last_fill"] < 1.0):
                return
            expected = pending["start_position"] + (
                pending["filled"] if pending["side"] == "buy" else -pending["filled"]
            )
            if snapshot.positions.get(pending["symbol"], 0) != expected:
                pending["stable_count"] = 0
                return
            fingerprint = (snapshot.cash, tuple(sorted(snapshot.positions.items())))
            if pending["snapshot_tick"] == msg.tick:
                return
            pending["snapshot_tick"] = msg.tick
            if pending["fingerprint"] == fingerprint:
                pending["stable_count"] += 1
            else:
                pending["fingerprint"] = fingerprint
                pending["stable_count"] = 1
            if pending["stable_count"] >= 2:
                self.portfolio.apply_server_update(snapshot)
                self._pending_order = None
                logger.info("IOC settled by account snapshots; staying connected")
            return

    async def _on_session_event(self, msg):
        self._enqueue_response(msg.event, msg.message, msg.data or {})
        await super()._on_session_event(msg)
        if msg.event == "SESSION_PREOPEN":
            self._session_open = False

    async def _place_order(self, signal, response=None):
        if (not self._session_open or not self._portfolio_ready or
                self._pending_order is not None or
                self._reject_count >= MAX_SERVER_ERRORS):
            return False
        now = time.monotonic()
        if now - self._last_send < MIN_SEND_INTERVAL:
            return False
        if signal.quantity <= 0 or not valid_price(signal.price):
            return False
        if signal.side == "sell":
            if not self.portfolio.can_sell(signal.symbol, signal.quantity):
                return False
        else:
            cost = signal.quantity * signal.price * (
                1 + self._owner._taker_fee + EDGE_BUFFER
            )
            if (self.portfolio.cash < cost or
                    not self.portfolio.can_buy(signal.symbol, signal.quantity, signal.price)):
                return False
        approved, reason = self.risk.check_order(
            signal.symbol, signal.side, signal.quantity, signal.price,
            self.portfolio, self.market,
        )
        if not approved:
            if response is not None and response["warned"] != reason:
                logger.warning("EVENT locally blocked: %s", reason)
                response["warned"] = reason
            return False
        self._pending_order = dict(
            sent=now, ack=False, symbol=signal.symbol, side=signal.side,
            quantity=signal.quantity, filled=0, last_fill=now,
            start_position=self.portfolio.positions.get(signal.symbol, 0),
            fingerprint=None, stable_count=0, snapshot_tick=None,
            response=response,
        )
        self._last_send = now
        try:
            await self._send(PlaceOrder(
                team_id=config.TEAM_ID, symbol=signal.symbol, side=signal.side,
                order_type="ioc", price=signal.price, quantity=signal.quantity,
            ))
        except Exception:
            self._portfolio_ready = False
            await self._ws.close()
            raise
        self._owner.order_sent(signal)
        if response is not None:
            response["sent"] = True
            elapsed = time.monotonic() - response["received"]
            lag = (self._server_tick - response["tick"]
                   if self._server_tick is not None and response["tick"] is not None
                   else None)
            logger.info("EVENT ORDER SENT %s %s latency=%.3fs observed_tick_lag=%s",
                        signal.symbol, signal.side, elapsed, lag)
        logger.info("SENT IOC %s %d %s @ %.4f",
                    signal.side.upper(), signal.quantity, signal.symbol, signal.price)
        return True

    async def trading_loop(self):
        while True:
            await asyncio.sleep(config.TICK_INTERVAL_SEC)
            if (not self._session_open or not self._portfolio_ready or
                    self._pending_order is not None or
                    self._reject_count >= MAX_SERVER_ERRORS):
                continue
            try:
                item = self._responses[0] if self._responses else None
                if item is not None:
                    now = time.monotonic()
                    lag = (self._server_tick - item["tick"]
                           if self._server_tick is not None and item["tick"] is not None
                           else None)
                    if now - item["received"] > 20 or (lag is not None and lag >= 60):
                        logger.error("EVENT RESPONSE DEADLINE MISSED: %s", item["event"])
                        self._responses.popleft()
                        continue
                    signal = self._response_signal(item)
                    if signal is not None:
                        await self._place_order(signal, response=item)
                    elif item["warned"] != "no feasible order":
                        logger.warning("EVENT WAIT: no valid funded order; not counted as response")
                        item["warned"] = "no feasible order"
                    continue
                signal = self._owner.on_tick(self.market, self.portfolio)
                if signal is not None:
                    await self._place_order(signal)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Trading error; skipping iteration")

    async def _watch_order(self, ws):
        while True:
            await asyncio.sleep(0.25)
            pending = self._pending_order
            if pending is not None and time.monotonic() - pending["sent"] >= 15:
                logger.warning("No reliable IOC completion after 15s; reconnecting")
                self._portfolio_ready = False
                await ws.close()
                return

    async def listen(self):
        self._portfolio_ready = False
        self._pending_order = None
        ws = self._ws
        connected_at = time.monotonic()
        watchdog = asyncio.create_task(self._watch_order(ws))
        seen_trades = set()
        try:
            async for raw in ws:
                try:
                    msg = parse_message(json.loads(raw))
                except (KeyError, ValueError):
                    logger.warning("Unrecognised exchange message")
                    continue
                if isinstance(msg, BookSnapshot):
                    self.market.update_book(msg)
                elif isinstance(msg, TradeExecution):
                    if msg.trade_id in seen_trades:
                        continue
                    seen_trades.add(msg.trade_id)
                    self.market.update_trade(msg)
                    pending = self._pending_order
                    if pending is not None and msg.symbol == pending["symbol"]:
                        ours = (pending["side"] == "buy" and msg.buyer_id == config.TEAM_ID
                                or pending["side"] == "sell" and msg.seller_id == config.TEAM_ID)
                        if ours:
                            pending["filled"] += msg.quantity
                            pending["last_fill"] = time.monotonic()
                            pending["stable_count"] = 0
                    self._on_trade(msg)
                elif isinstance(msg, PortfolioUpdate):
                    self.portfolio.apply_server_update(msg)
                    pending = self._pending_order
                    if not self._portfolio_ready:
                        self._pending_order = None
                        self._portfolio_ready = True
                        logger.info("Portfolio synchronised")
                    elif (pending is not None and pending["ack"] and
                          pending["filled"] >= pending["quantity"]):
                        self._pending_order = None
                elif isinstance(msg, OrderAck):
                    pending = self._pending_order
                    if (pending is not None and msg.team_id == config.TEAM_ID and
                            msg.symbol == pending["symbol"] and msg.side == pending["side"]):
                        pending["ack"] = True
                        response = pending["response"]
                        if response is not None:
                            if response in self._responses:
                                self._responses.remove(response)
                            self._completed_responses += 1
                            logger.info("EVENT ORDER ACKNOWLEDGED order_id=%s count=%d",
                                        msg.order_id, self._completed_responses)
                    logger.info("ACK %s %s qty=%s", msg.symbol, msg.side, msg.quantity)
                elif isinstance(msg, ErrorMsg):
                    self._reject_count += 1
                    logger.error("Exchange error [%s]: %s (errors %d/%d)",
                                 msg.code, msg.message, self._reject_count, MAX_SERVER_ERRORS)
                    pending = self._pending_order
                    if pending is not None and pending["response"] is not None:
                        pending["response"]["sent"] = False
                    self._portfolio_ready = False
                    await ws.close()
                    break
                elif isinstance(msg, SessionEvent):
                    await self._on_session_event(msg)
                elif isinstance(msg, Leaderboard):
                    self._on_leaderboard(msg)
            # The SDK runner reconnects when this listener returns normally.
        finally:
            self._portfolio_ready = False
            self._connected_seconds += time.monotonic() - connected_at
            elapsed = max(0.001, time.monotonic() - self._started_at)
            logger.info("Process socket uptime %.2f%% (venue grading is authoritative)",
                        100 * self._connected_seconds / elapsed)
            watchdog.cancel()
            try:
                await watchdog
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    try:
        MyTrader().run()
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")
