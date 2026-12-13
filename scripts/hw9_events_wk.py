"""Supplementary deterministic desk + NEWS exercise, separate from the required SimSession.

Run as a standalone process with PYTHONPATH=engine:. python scripts/hw9_events_wk.py.
Use finale_e2e's desk, fee announcement, headline broadcast and kill-file drill.
HeadlessArena drives the same ExchangeServer in memory. No sockets or course data.
"""

import asyncio
import contextlib
import io
import json
import os
import tempfile
import time
from collections import deque
from pathlib import Path

from scripts.finale_e2e import DESK, TEAM


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


async def run():
    from shared.messages import PlaceOrder, SessionEvent
    from sim.arena import HeadlessArena
    from sim.bots import PassiveMarketMaker, SimBot

    from team.trader_finale_wk import PRIMARY, FinaleBot
    from team.trader_shipped_wk import ShippedFinaleTraderWK

    seat, desk, maker = SimBot(TEAM), SimBot(DESK), PassiveMarketMaker("demo_mm")
    arena = HeadlessArena([seat, desk, maker], symbols=["AAPL", "AMD"], seed=7)
    server = arena.server
    owner = ShippedFinaleTraderWK()
    bot = FinaleBot(owner, [])
    bot._pending_news = deque()
    orders, fills, acks = [], [], []
    portfolio = seat.portfolio
    start = portfolio.cash

    class LocalWire:
        async def send(self, raw):
            order = PlaceOrder.model_validate_json(raw)
            orders.append(
                {
                    "source": phase,
                    "symbol": order.symbol,
                    "side": order.side,
                    "qty": order.quantity,
                    "limit": order.price,
                    "type": order.order_type,
                }
            )
            await server._handle_place_order(seat.client, order, TEAM)

    async def deliver():
        # Deliver the server's frames after send returns, just as on the wire.
        while seat.client.sent:
            raw = seat.client.sent.popleft()
            frame = json.loads(raw)
            require(frame["type"] != "error", str(frame))
            if frame["type"] == "order_ack":
                acks.append(frame["symbol"])
            if frame["type"] == "trade_execution" and TEAM in (
                frame["buyer_id"],
                frame["seller_id"],
            ):
                fills.append(
                    {
                        "symbol": frame["symbol"],
                        "side": "buy" if TEAM == frame["buyer_id"] else "sell",
                        "qty": frame["quantity"],
                        "price": frame["price"],
                        "taker": frame["fee"] if TEAM == frame["taker_id"] else 0,
                        "rebate": frame["maker_rebate"]
                        if TEAM == frame["maker_id"]
                        else 0,
                    }
                )
            await bot.handle_frame(raw)

    bot._ws = LocalWire()
    bot.risk.on_connect(PRIMARY)
    try:
        # Sync the pre-open account first. The next PortfolioUpdate is a grant,
        # and the opening leaderboard supplies its actual cost basis.
        await server._send(seat.client, server._build_leaderboard())
        await deliver()
        await arena.open_session()
        await server._send(seat.client, server._build_leaderboard())
        await server.announce_fee_schedule(None)
        await server._send(seat.client, portfolio.to_message(server.ref_prices))
        for sym in arena.symbols:
            px = round(arena.ref(sym), 2)
            await arena.order(maker, sym, "buy", 30, px - 0.05)
            await arena.order(maker, sym, "sell", 30, px + 0.05)
            await server._broadcast(server._make_snapshot(sym, server.books[sym]))
        await deliver()
        require(owner.books_ready and bot._session_open, "not synchronized")
        require(
            owner.on_tick(bot.market, bot.portfolio) is None, "unexpected base order"
        )
        grant = dict(portfolio.positions)
        phase = "desk"
        await arena.order(desk, "AAPL", "buy", 3, arena.best_ask("AAPL"), "ioc")
        await deliver()
        # Poll just beyond the grouping window without sleeping or changing the model.
        require(await bot.finale_step(time.monotonic() + 0.25) == 1, str(bot.fin))
        await deliver()
        phase = "news"
        text = "AMD raises full-year guidance after strong Q4"
        event = SessionEvent(
            event="NEWS",
            message=text,
            data={
                "symbol": "AMD",
                "id": "demo-1",
                "source": "Wire",
                "tick": server.tick,
                "headline": text,
            },
        )
        await server._broadcast(event)
        await deliver()
        require(await bot.finale_step() == 1, str(bot.fin))
        await deliver()
        require(len(fills) == 2, str(orders))
        opened = dict(portfolio.positions)
        phase = "operator flatten"
        bot.risk.kill_file.write_text("flatten\n")
        require(await bot.risk_step() == 2, str(bot.risk.books))
        await deliver()
        denied = bot.risk.check(
            PRIMARY,
            "AAPL",
            "buy",
            1,
            arena.best_ask("AAPL"),
            bot.positions(),
            bid=arena.best_bid("AAPL"),
            ask=arena.best_ask("AAPL"),
        )
        require(bot.risk.killed and not denied.ok, "new risk accepted after kill")
        require(len(acks) == len(orders) == len(fills) == 4, str((acks, orders, fills)))
        require(
            portfolio.positions == grant
            and bot.portfolio.positions == grant
            and not any(b.pos for b in bot.risk.books.values())
            and not any(p[4] for p in bot.risk.in_flight),
            "open exposure at close",
        )
        require(arena.cancel_all(seat) == 0, "unexpected resting order")
        fees = sum(f["taker"] for f in fills)
        rebates = sum(f["rebate"] for f in fills)
        gross = sum(
            f["price"] * f["qty"] * (1 if f["side"] == "sell" else -1) for f in fills
        )
        net = gross - fees + rebates
        for actual, expected in [
            (portfolio.total_fees_paid, fees),
            (portfolio.total_rebates_earned, rebates),
            (portfolio.cash - start, net),
            (bot.risk.session_pnl(), net),
        ]:
            require(abs(actual - expected) < 1e-8, str((actual, expected)))
        await arena.close_session()
        await deliver()
        require(
            not server.session_open and not bot._session_open, "close not acknowledged"
        )
        require(not bot.reconcile_close(bot._last_row), "closing ledger mismatch")
        eod = json.loads(
            next(Path(os.environ["REPORTS_DIR"]).glob("eod*.json")).read_text()
        )["checks"]
        require(all(c["ok"] for c in eod.values()), str(eod))
        return {
            "experiment": "Supplementary local exchange, scripted events, no live data",
            "seed": 7,
            "events": [
                {"desk": DESK, "buy": 3, "symbol": "AAPL"},
                {"news": text, "symbol": "AMD"},
            ],
            "orders": orders,
            "acknowledgements": len(acks),
            "fills": fills,
            "grant": grant,
            "opened": opened,
            "taker_fees": round(fees, 8),
            "maker_rebates": rebates,
            "ledger_fees": round(portfolio.total_fees_paid, 8),
            "start_cash": start,
            "end_cash": round(portfolio.cash, 8),
            "gross_pnl": round(gross, 8),
            "net_pnl": round(net, 8),
            "risk_pnl": round(bot.risk.session_pnl(), 8),
            "reconciled": True,
            "kill_source": bot.risk.kill_source,
            "blocked": denied.reason.split(":")[0],
            "grant_preserved": True,
            "own_positions_flat": True,
            "session_closed": True,
            "exchange_checks": {k: v["ok"] for k, v in eod.items()},
        }
    finally:
        bot.risk.on_disconnect(PRIMARY)
        bot._ws = None
        if server.session_open:
            await arena.close_session()
        arena.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(
            TEAM_ID=TEAM,
            SEASON_PERSIST="false",
            RISK_DIR=tmp,
            SESSIONS_DIR=tmp,
            STRUCTLOG_DIR=tmp,
            REPORTS_DIR=tmp,
            BASE_PRICES_PATH=str(Path(tmp) / "prices.json"),
            TAKER_FEE_RATE="0.0005",
            MAKER_TAKER="true",
            HOUSE_TEAM_IDS=DESK,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            result = asyncio.run(run())
        print(json.dumps(result, indent=2))
