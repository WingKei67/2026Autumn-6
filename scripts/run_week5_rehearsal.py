"""Accelerated LOCAL Week 5 rehearsal — the three Part A risk rules.

Not a Friday live recording. The bot talks to the real exchange over a real
WebSocket; matching, circuit breakers and settlement are the engine's own.
A controlled local counterparty supplies liquidity.

Verifies, end to end, what the unit tests cannot:
  1. no forced liquidation of the account,
  2. position per symbol never exceeds season/week05.json's position_limit,
  3. activity resumes after TRADING_RESUMED — we halt a symbol the bot is
     actively trading, right after its earnings event, and watch what it does.

    python3 scripts/run_week5_rehearsal.py
"""

import argparse
import asyncio
import contextlib
import logging
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
RUNTIME = pathlib.Path(tempfile.mkdtemp(prefix="week5-rehearsal-"))
# Set before project imports so .env cannot route this test at the live venue.
os.environ.update(
    EXCHANGE_URL="ws://127.0.0.1:1",
    TEAM_ID="6_rings_trader_4",
    ARENA_TOKEN="",
    GAME_WEEK="5",
    SCENARIO_PATH=str(ROOT / "season/week05.json"),
    SEASON_DIR=str(ROOT / "season"),
    SEASON_PERSIST="false",
    ROSTER_PATH=str(RUNTIME / "absent-roster.json"),
    SEASON_PATH=str(RUNTIME / "season.json"),
    AUTH_REQUIRED="false",
    BASE_PRICES_PATH=str(RUNTIME / "absent-base.json"),
    SEAT_POSITION_CAP="150",
)
sys.path[:0] = [str(ROOT), str(ROOT / "engine")]

import websockets  # noqa: E402
import exchange.config as exchange_config  # noqa: E402
from exchange.server import ExchangeServer, Portfolio  # noqa: E402
from shared.messages import PlaceOrder  # noqa: E402
import team.trader as student  # noqa: E402
from team.ledger import Ledger  # noqa: E402

HALT_SYMBOL = "NFLX"      # week 5 fires NFLX earnings at t300
HALT_AT_TICK = 318        # a few ticks in, while the ride plan is still working
HALT_SECONDS = 0.5        # the engine auto-resumes after this (wall clock, so keep it short here)
TICKS = 460


class CounterpartySink:
    async def send(self, raw: str) -> None:
        pass


async def run(real_time: bool = False) -> None:
    (ROOT / "evidence").mkdir(exist_ok=True)
    logfile = ROOT / "evidence/week5_rehearsal.log"
    logging.basicConfig(
        level=logging.INFO, force=True, filename=logfile, filemode="w",
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.info("LOCAL ACCELERATED WEEK 5 REHEARSAL — not a Friday live recording")

    student._config.ARENA_TOKEN = ""
    student._config.TICK_INTERVAL_SEC = 0.1 if real_time else 0.001
    student.DROP_AFTER_S = 0.0          # this rehearsal is about halts, not reconnects
    student.STATUS_EVERY_S = 30.0

    venue = ExchangeServer()
    exchange_config.SESSIONS_DIR = str(RUNTIME / "recordings")
    maker = "rehearsal_mm"
    venue.portfolios[maker] = Portfolio(
        team_id=maker, role="broker", level=1, cash=10_000_000.0)
    sink = CounterpartySink()

    sent: list[tuple] = []      # (tick, symbol, side, qty, bot_thought_halted, after_resume)
    halted_at = resumed_at = None
    resumed_flag = [False]      # flipped by the bot's own TRADING_RESUMED handler

    async with websockets.serve(venue.handle_client, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        student._config.EXCHANGE_URL = f"ws://127.0.0.1:{port}"
        owner = student.MyTrader()
        if not real_time:
            owner.now = lambda: float(venue.tick)
        bot = student._Bot(owner)
        bot._state_path = RUNTIME / "bot.json"
        bot.ledger = Ledger()

        # Record what actually reaches the wire. Wrapping _place_order would
        # count attempts the halt guard turns away, which is the opposite of
        # what we are testing, so wrap _send and keep only PlaceOrder frames.
        inner_send = bot._send

        async def record(msg):
            if isinstance(msg, PlaceOrder):
                # Tick numbers cannot be aligned with a bot running concurrently,
                # so record the bot's OWN view at the moment it sends: did it
                # believe this symbol was halted? That is the real invariant.
                sent.append((venue.tick, msg.symbol, msg.side, msg.quantity,
                             msg.symbol in owner._halted or owner._market_halt,
                             resumed_flag[0]))
            await inner_send(msg)
        bot._send = record

        inner_resume = owner._on_resume

        def on_resume(event, data):
            inner_resume(event, data)
            if HALT_SYMBOL not in owner._halted:
                resumed_flag[0] = True
        owner._on_resume = on_resume

        task = asyncio.create_task(bot.run())
        try:
            for _ in range(200):
                if bot._connects and not bot._resync:
                    break
                await asyncio.sleep(0.01)
            assert bot._connects and not bot._resync, "initial connect/resync failed"
            await venue.open_session()

            # Run past the halt, then keep going until the engine's own
            # auto-resume fires and the bot has had ticks to act on it. The
            # resume is on a wall clock, the loop is on ticks, so waiting for
            # the condition is the only stable way to bound this.
            POST_RESUME_TICKS = 40
            while True:
                if (venue.tick >= TICKS and resumed_at is not None
                        and venue.tick >= resumed_at + POST_RESUME_TICKS):
                    break
                if venue.tick > TICKS + 1200:
                    break                       # safety net: never spin forever
                await venue.advance_tick()
                if venue.session_open:
                    for symbol, book in list(venue.books.items()):
                        book.cancel_team_orders(maker)
                        mark = venue.ref_prices[symbol]
                        for side, price in (("buy", round(mark * 0.9995, 2)),
                                            ("sell", round(mark * 1.0005, 2))):
                            await venue._handle_place_order(
                                sink,
                                PlaceOrder(team_id=maker, symbol=symbol, side=side,
                                           quantity=100, price=price,
                                           order_type="limit"),
                                maker)
                for symbol, book in list(venue.books.items()):
                    await venue._broadcast(venue._make_snapshot(symbol, book))
                await venue._broadcast(venue._build_leaderboard())

                if venue.tick >= HALT_AT_TICK and halted_at is None:
                    halted_at = venue.tick
                    await venue._halt_symbol(
                        HALT_SYMBOL, "rehearsal circuit breaker", HALT_SECONDS)
                # Read the resume off the BOT's own state, not the venue's.
                # The engine resumes on a wall-clock timer that can fire
                # mid-tick, so polling the venue lags by up to one tick and
                # would charge post-resume orders to the halt window. What we
                # actually want to test is when the bot learned about it.
                if (halted_at is not None and resumed_at is None
                        and HALT_SYMBOL not in owner._halted):
                    resumed_at = venue.tick

                await asyncio.sleep(1.0 if real_time else 0.01)

            await venue.close_session(persist=False)
            await asyncio.sleep(0.2)

            # ── the three rules ────────────────────────────────────────
            assert halted_at is not None, "the rehearsal never halted the symbol"
            assert resumed_at is not None, f"{HALT_SYMBOL} never resumed"

            during = [s for s in sent if s[4]]            # bot sent while it knew it was halted
            after = [s for s in sent if s[5] and s[1] == HALT_SYMBOL]
            limit = student.VENUE_POSITION_LIMIT
            row = next(r for r in venue._build_leaderboard().traders
                       if r["team_id"] == student._config.TEAM_ID)
            over = {s: q for s, q in row["positions"].items() if abs(q) > limit}

            print("LOCAL ACCELERATED WEEK 5 REHEARSAL — not Friday participation")
            print("LOG", logfile)
            print(f"  halt {HALT_SYMBOL} at t{halted_at}, resumed at t{resumed_at}")
            print(f"  orders sent while bot knew it was halted : {len(during)}   (want 0)")
            print(f"  {HALT_SYMBOL} orders after TRADING_RESUMED        : {len(after)}   (want >0)")
            print(f"  rejects                             : {bot.rejects}"
                  f"   (budget {student.REJECT_BUDGET}, rule <10)")
            print(f"  liquidated                          : {row.get('liquidated')}")
            print(f"  positions over the {limit}-share limit  : {over or 'none'}")
            print(f"  total orders sent / fills           : {len(sent)}"
                  f" / {logfile.read_text().count('FILL ')}")

            if during:
                print("  DEBUG orders sent while the bot knew of a halt:", during)
            assert not during, f"sent {len(during)} orders into a halted book"
            assert after, f"no {HALT_SYMBOL} order after TRADING_RESUMED"
            assert not row.get("liquidated"), "the account was force-liquidated"
            assert not over, f"position limit exceeded: {over}"
            assert bot.rejects < 10, f"{bot.rejects} rejects — the rule is fewer than 10"
            print("\nPASSED: no liquidation, limits held, activity resumed after the halt")
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--realtime", action="store_true",
                    help="use the ordinary one-second venue clock")
    asyncio.run(run(real_time=ap.parse_args().realtime))
