"""Offline execution tests for the Week 3 hard requirements."""
import asyncio
import time
from types import SimpleNamespace

from team import trader as mod


class Market:
    def __init__(self, price=100.0):
        self.price = price

    def symbols(self):
        return ["NVDA", "TSLA", "AAPL"]

    def mid_price(self, symbol):
        return self.price

    def best_bid(self, symbol):
        return self.price - 0.01

    def best_ask(self, symbol):
        return self.price + 0.01


class Portfolio:
    def __init__(self, cash=100000.0, positions=None):
        self.cash = cash
        self.positions = dict(positions or {})

    def can_buy(self, symbol, quantity, price):
        return quantity > 0 and self.cash >= quantity * price * 1.005

    def can_sell(self, symbol, quantity):
        return 0 < quantity <= self.positions.get(symbol, 0)

    def apply_server_update(self, msg):
        self.cash = msg.cash
        self.positions = dict(msg.positions)


def setup_bot(cash=100000.0, positions=None, target=105.0):
    bot = mod.ExecutionBot(mod.MyTrader())
    bot.market = Market()
    bot.portfolio = Portfolio(cash, positions)
    bot.risk = SimpleNamespace(check_order=lambda *args: (True, "ok"))
    bot._session_open = True
    bot._portfolio_ready = True
    bot._server_tick = 1000
    bot._enqueue_response("SHOCK", "earnings", {
        "shock_id": "test-1", "affected": ["NVDA"],
        "prices": {"NVDA": target},
    })
    return bot


def test_shock_reduces_affected_inventory_immediately():
    # Bearish target (below the 100 mid): reduce the affected holding first.
    bot = setup_bot(positions={"NVDA": 3}, target=95.0)
    signal = bot._response_signal(bot._responses[0])
    assert (signal.symbol, signal.side, signal.quantity) == ("NVDA", "sell", 1)


def test_no_affected_inventory_trims_other_portfolio_risk():
    bot = setup_bot(positions={"AAPL": 2}, target=95.0)
    signal = bot._response_signal(bot._responses[0])
    assert (signal.symbol, signal.side, signal.quantity) == ("AAPL", "sell", 1)


def test_bullish_shock_buys_affected_before_reducing():
    # Oct 16 direction fix: a target above the market buys one share first,
    # even while holding the affected symbol.
    bot = setup_bot(positions={"NVDA": 3})
    signal = bot._response_signal(bot._responses[0])
    assert (signal.symbol, signal.side, signal.quantity) == ("NVDA", "buy", 1)


def test_cash_only_account_can_submit_one_share_entry():
    bot = setup_bot()
    signal = bot._response_signal(bot._responses[0])
    assert (signal.symbol, signal.side, signal.quantity) == ("NVDA", "buy", 1)


def test_no_assets_never_causes_invalid_order():
    bot = setup_bot(cash=0)
    assert bot._response_signal(bot._responses[0]) is None


def test_account_drawdown_does_not_prevent_inventory_reduction():
    bot = setup_bot(positions={"NVDA": 1})
    bot._owner._peak_equity = 200000.0
    assert bot._response_signal(bot._responses[0]).side == "sell"


def test_duplicate_shock_is_not_counted_twice():
    bot = setup_bot()
    bot._enqueue_response("SHOCK", "earnings", {
        "shock_id": "test-1", "affected": ["NVDA"],
        "prices": {"NVDA": 105.0},
    })
    assert len(bot._responses) == 1


def test_calendar_announcement_is_not_treated_as_fired_shock():
    bot = setup_bot()
    bot._enqueue_response("CALENDAR", "schedule", {"events": []})
    assert len(bot._responses) == 1


def test_event_order_is_sent_without_trend_history():
    async def scenario():
        bot = setup_bot(positions={"NVDA": 1})
        sent = []
        async def send(msg):
            sent.append(msg)
        bot._send = send
        event = bot._responses[0]
        signal = bot._response_signal(event)
        assert await bot._place_order(signal, response=event)
        assert len(sent) == 1 and sent[0].order_type == "ioc"
        assert bot._pending_order is not None
        assert bot._completed_responses == 0  # Requires server ACK.
        assert not await bot._place_order(signal, response=event)
        assert len(sent) == 1
    asyncio.run(scenario())


def test_five_errors_stop_new_orders():
    async def scenario():
        bot = setup_bot(positions={"NVDA": 1})
        bot._reject_count = mod.MAX_SERVER_ERRORS
        async def unexpected_send(msg):
            raise AssertionError("Must not send")
        bot._send = unexpected_send
        assert not await bot._place_order(bot._response_signal(bot._responses[0]))
    asyncio.run(scenario())


def test_unsynchronised_account_never_sends():
    async def scenario():
        bot = setup_bot(positions={"NVDA": 1})
        bot._portfolio_ready = False
        assert not await bot._place_order(bot._response_signal(bot._responses[0]))
    asyncio.run(scenario())


def test_local_risk_rejection_does_not_send_to_server():
    async def scenario():
        bot = setup_bot(positions={"NVDA": 1})
        bot.risk = SimpleNamespace(check_order=lambda *args: (False, "blocked"))
        assert not await bot._place_order(
            bot._response_signal(bot._responses[0]), bot._responses[0]
        )
        assert bot._reject_count == 0
    asyncio.run(scenario())


def test_partial_ioc_can_settle_without_disconnect():
    bot = setup_bot(positions={"NVDA": 3})
    bot._responses.clear()
    bot._pending_order = dict(
        sent=time.monotonic() - 5, ack=True, symbol="NVDA", side="sell",
        quantity=3, filled=1, start_position=3,
        last_fill=time.monotonic() - 4, fingerprint=None,
        stable_count=0, snapshot_tick=None, response=None,
    )
    entry = dict(team_id=mod.config.TEAM_ID, cash=100099.0,
                 positions={"NVDA": 2}, realized_pnl=0.0,
                 unrealized_pnl=0.0, net_worth=100299.0,
                 total_fees_paid=1.0)
    # Exercise the state machine independently of optional wire-model fields.
    bot._read_account = lambda row: SimpleNamespace(**row)
    bot._on_leaderboard(SimpleNamespace(tick=1010, traders=[entry]))
    assert bot._pending_order is not None
    bot._on_leaderboard(SimpleNamespace(tick=1011, traders=[entry]))
    assert bot._pending_order is None
    assert bot._portfolio_ready
    assert bot.portfolio.positions == {"NVDA": 2}


def test_received_shock_reaches_actual_send_and_ack(monkeypatch):
    async def scenario():
        bot = setup_bot(positions={"NVDA": 3})
        bot._responses.clear()
        bot._seen_events.clear()
        table = {}
        class Socket:
            def __init__(self):
                self.queue = asyncio.Queue()
            def __aiter__(self):
                return self
            async def __anext__(self):
                value = await self.queue.get()
                if value is None:
                    raise StopAsyncIteration
                return value
            async def close(self):
                await self.queue.put(None)
        ws = Socket()
        bot._ws = ws
        async def feed(msg):
            key = str(len(table))
            table[key] = msg
            await ws.queue.put(mod.json.dumps(key))
        monkeypatch.setattr(mod, "parse_message", lambda key: table[key])
        monkeypatch.setattr(mod.config, "TICK_INTERVAL_SEC", 0.001)
        entry = dict(team_id=mod.config.TEAM_ID, cash=100000.0,
                     positions={"NVDA": 3}, realized_pnl=0.0, net_worth=100300.0)
        bot._read_account = lambda row: SimpleNamespace(**row)
        sent = []
        async def send(order):
            sent.append(order)
            await feed(mod.OrderAck(
                order_id="real-test-id", team_id=mod.config.TEAM_ID,
                symbol=order.symbol, side=order.side, price=order.price,
                quantity=order.quantity,
            ))
        bot._send = send
        listener = asyncio.create_task(bot.listen())
        trading = asyncio.create_task(bot.trading_loop())
        try:
            await feed(mod.Leaderboard(tick=1000, traders=[entry], brokers=[], exchange_fees=0))
            await feed(mod.SessionEvent(event="SHOCK", message="earnings",
                                       data={"affected": ["NVDA"]}))
            async def wait_ack():
                while bot._completed_responses == 0:
                    await asyncio.sleep(0.001)
            await asyncio.wait_for(wait_ack(), timeout=2)
            assert len(sent) == 1
            assert sent[0].side == "sell" and sent[0].quantity == 1
            assert bot._server_tick == 1000
            assert bot._completed_responses == 1
            assert not bot._responses
        finally:
            listener.cancel()
            trading.cancel()
            for task in (listener, trading):
                try:
                    await task
                except asyncio.CancelledError:
                    pass
    asyncio.run(scenario())
