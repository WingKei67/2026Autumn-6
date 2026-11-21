"""Accelerated LOCAL Phase 3 stress session — every guard under fire, end to end.

Not a Friday live recording. The bot talks to the real exchange engine over a real
WebSocket (matching, circuit breakers, SSR, IPO are the engine's own); a controlled
local market maker supplies liquidity. The week-6 scenario runs (INTC and MSFT
earnings, the VLTA IPO, an econ print) and on top of it we inject, in order:

  1. a TRADING_HALT on INTC a few ticks after its earnings fire, while the bot rides it
  2. a market-wide flash-crash SHOCK (−3…−6%, ramped): gaps, velocity halts, SSR
  3. a HUMAN kill switch mid-session: `flatten` written to the control file while
     rides are open, then `off` ~60 ticks later
  4. a dropped socket (the bot must reconnect without tripping the outage trigger)
  5. the teacher lifts every circuit breaker (MARKET_RESUMED): a flatten exit that
     a halt held back must now go out, even though the switch was reset meanwhile

and check: no crash, no reject storm, no runaway position, no order into a halted
book, nothing but exits while the switch is on, and every symbol the flatten took
over ends flat.

    python scripts/run_phase3_stress.py            # ~1 min; log → evidence/phase3_stress.log
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import os
import pathlib
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
RUNTIME = pathlib.Path(tempfile.mkdtemp(prefix="phase3-stress-"))
# Set before project imports so .env cannot route this test at the live venue.
os.environ.update(
    EXCHANGE_URL="ws://127.0.0.1:1", TEAM_ID="6_rings_trader_4", ARENA_TOKEN="",
    GAME_WEEK="6", SCENARIO_PATH=str(ROOT / "season/week06.json"),
    SEASON_DIR=str(ROOT / "season"), SEASON_PERSIST="false",
    ROSTER_PATH=str(RUNTIME / "absent-roster.json"), SEASON_PATH=str(RUNTIME / "season.json"),
    AUTH_REQUIRED="false", BASE_PRICES_PATH=str(RUNTIME / "absent-base.json"),
    SEAT_POSITION_CAP="300",
)
sys.path[:0] = [str(ROOT), str(ROOT / "engine")]

import websockets  # noqa: E402
import exchange.config as exchange_config  # noqa: E402
from exchange.server import ExchangeServer, Portfolio  # noqa: E402
from shared.messages import PlaceOrder  # noqa: E402
import team.risk as risk_mod  # noqa: E402
import team.trader as student  # noqa: E402
from team.ledger import Ledger  # noqa: E402

TICK_S = 0.03            # wall seconds per venue tick (the bot's clock runs in ticks)
END_TICK = 1000          # past the econ print at t950
HALT_SECONDS = 1.0       # wall clock: the engine auto-resumes after this
FLATTEN_HOLD_TICKS = 60


class Sink:
    async def send(self, raw: str) -> None:
        pass


async def run() -> int:
    (ROOT / "evidence").mkdir(exist_ok=True)
    logfile = ROOT / "evidence/phase3_stress.log"
    logging.basicConfig(level=logging.INFO, force=True, filename=logfile, filemode="w",
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.info("LOCAL ACCELERATED PHASE 3 STRESS SESSION — not a Friday live recording")

    student._config.ARENA_TOKEN = ""
    student._config.TICK_INTERVAL_SEC = 0.01
    student.DROP_AFTER_S = 0.0
    risk_mod.STATE_DIR = RUNTIME

    venue = ExchangeServer()
    exchange_config.SESSIONS_DIR = str(RUNTIME / "recordings")
    maker = "stress_mm"
    venue.portfolios[maker] = Portfolio(team_id=maker, role="broker", level=1, cash=50_000_000.0)
    sink = Sink()

    sent: list[tuple] = []          # (tick, symbol, side, qty, believed halted, price, strategy qty, kill on)
    phase: dict[str, int | None] = {"event": None, "halt": None, "shock": None, "flatten": None,
                                    "tripped": None, "off": None, "drop": None, "lift": None,
                                    "flatten_done": None}
    flatten_set: set[str] = set()

    async with websockets.serve(venue.handle_client, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        student._config.EXCHANGE_URL = f"ws://127.0.0.1:{port}"
        owner = student.MyTrader()
        owner.now = lambda: float(venue.tick)
        owner.risk.state_dir = RUNTIME
        bot = student._Bot(owner)
        bot._state_path = RUNTIME / "bot.json"
        bot._session_path = RUNTIME / "bot.session.json"
        bot.ledger = Ledger()
        ctl = owner.risk.control_path

        inner_send = bot._send

        async def record(msg):
            if isinstance(msg, PlaceOrder):
                sent.append((venue.tick, msg.symbol, msg.side, msg.quantity,
                             msg.symbol in owner._halted or owner._market_halt
                             or msg.symbol in owner.risk.halts.halted or owner.risk.halts.market_halt,
                             msg.price, owner.risk.book.qty.get(msg.symbol, 0), owner.risk.kill.tripped))
            await inner_send(msg)
        bot._send = record

        inner_event = owner.on_event

        def on_event(event, message, data):
            inner_event(event, message, data)
            if event == "CALENDAR_EVENT" and "INTC" in (data.get("affected") or []) and phase["event"] is None:
                phase["event"] = venue.tick
        owner.on_event = on_event

        task = asyncio.create_task(bot.run())
        try:
            for _ in range(300):
                if bot._connects and not bot._resync:
                    break
                await asyncio.sleep(0.01)
            assert bot._connects and not bot._resync, "initial connect/resync failed"
            await venue.open_session()
            t_open = venue.tick
            max_pos: dict[str, int] = collections.defaultdict(int)
            while venue.tick < t_open + END_TICK:
                await venue.advance_tick()
                if venue.session_open:
                    for symbol, book in list(venue.books.items()):
                        book.cancel_team_orders(maker)
                        mark = venue.ref_prices.get(symbol)
                        if not mark:
                            continue
                        for side, price in (("buy", round(mark * 0.999, 2)), ("sell", round(mark * 1.001, 2))):
                            await venue._handle_place_order(sink, PlaceOrder(
                                team_id=maker, symbol=symbol, side=side, quantity=400,
                                price=price, order_type="limit"), maker)
                for symbol, book in list(venue.books.items()):
                    await venue._broadcast(venue._make_snapshot(symbol, book))
                await venue._broadcast(venue._build_leaderboard())
                row = next((r for r in venue._build_leaderboard().traders
                            if r["team_id"] == student._config.TEAM_ID), None)
                if row:
                    for s, q in row["positions"].items():
                        max_pos[s] = max(max_pos[s], abs(q))
                t = venue.tick
                # 1. halt INTC a few ticks after its earnings fire
                if phase["event"] is not None and phase["halt"] is None and t >= phase["event"] + 4:
                    phase["halt"] = t
                    await venue._halt_symbol("INTC", "stress: circuit breaker mid-ride", HALT_SECONDS)
                # 2. market-wide flash crash once INTC has resumed
                if phase["halt"] is not None and phase["shock"] is None and t >= phase["halt"] + 120:
                    phase["shock"] = t
                    await venue.inject_shock("flash_crash")
                # 3. the human pulls the switch while the shock rides are open
                if phase["shock"] is not None and phase["flatten"] is None and t >= phase["shock"] + 8:
                    phase["flatten"] = t
                    ctl.write_text("flatten\n")
                    logging.warning("STRESS: operator wrote 'flatten' to %s at t%d", ctl, t)
                if phase["flatten"] is not None and phase["off"] is None and t >= phase["flatten"] + FLATTEN_HOLD_TICKS:
                    phase["off"] = t
                    ctl.write_text("off\n")
                    logging.warning("STRESS: operator wrote 'off' at t%d", t)
                # 4. drop the socket once, later
                if phase["off"] is not None and phase["drop"] is None and t >= phase["off"] + 40 and bot._ws:
                    phase["drop"] = t
                    logging.warning("STRESS: dropping the socket at t%d", t)
                    await bot._ws.close()
                if phase["flatten"] is not None and phase["tripped"] is None and owner.risk.kill.flatten:
                    phase["tripped"] = next(int(tk) for tk, w in owner.risk.events if "manual flatten" in w)
                    flatten_set |= set(owner.risk.pending_exit) | {
                        w.split()[2].rstrip(":") for _, w in owner.risk.events if w.startswith("EXIT DONE")}
                if (phase["tripped"] is not None and phase["flatten_done"] is None
                        and not (owner.risk.pending_exit & flatten_set)):
                    phase["flatten_done"] = t
                # 5. the teacher lifts every circuit breaker
                if phase["drop"] is not None and phase["lift"] is None and t >= phase["drop"] + 30:
                    phase["lift"] = t
                    logging.warning("STRESS: teacher lifts all circuit breakers at t%d", t)
                    await venue.lift_circuit_breakers()
                await asyncio.sleep(TICK_S)

            await venue.close_session(persist=False)
            await asyncio.sleep(1.5)

            # ── checks ──────────────────────────────────────────────────
            row = next(r for r in venue._build_leaderboard().traders
                       if r["team_id"] == student._config.TEAM_ID)
            r = owner.risk
            into_halt = [s for s in sent if s[4]]
            before_trip = [s for s in sent if phase["flatten"] and phase["flatten"] <= s[0] < (phase["tripped"] or 1e12)]
            while_on = [s for s in sent if s[7]]                  # sent while the kill switch was on
            not_exits = [s for s in while_on if not (s[6] and (s[6] > 0) == (s[2] == "sell") and s[3] <= abs(s[6]))]
            done = {w.split()[2].rstrip(":") for _, w in r.events if w.startswith("EXIT DONE")}
            left = sorted(flatten_set - done)
            events = [(int(tk), what) for tk, what in r.events]
            log_text = logfile.read_text()
            blocks = collections.Counter(
                line.split("(")[-1].rstrip(")") for line in log_text.splitlines() if "RISK BLOCK" in line)
            cap = student.SEAT_POSITION_CAP
            over = {s: q for s, q in max_pos.items() if q > cap}
            print("LOCAL ACCELERATED PHASE 3 STRESS SESSION — not a Friday live recording")
            print("LOG", logfile)
            print(f"  phases (venue ticks): {phase}")
            print(f"  orders sent / fills / rejects            : {len(sent)} / {log_text.count(' FILL ')} / {bot.rejects}")
            print(f"  orders into a book the bot knew was halted: {len(into_halt)}   (want 0)")
            print(f"  largest |position| per symbol            : {dict(max_pos)}  (cap {cap}) → "
                  f"{'within' if not over else 'EXCEEDED ' + str(over)}")
            print(f"  liquidated                               : {row.get('liquidated')}")
            print("  risk events (tick, what):")
            for tk, what in events:
                print(f"     t{tk:<6d} {what}")
            print(f"  operator wrote 'flatten' t{phase['flatten']} → switch on t{phase['tripped']}; "
                  f"orders in between: {len(before_trip)}")
            print(f"  orders while the switch was on           : {[(s[0], s[2], s[1], s[3], s[6]) for s in while_on]}"
                  f"  (tick, side, symbol, qty, strategy qty before) → non-exits: {len(not_exits)}")
            print(f"  flatten took over {sorted(flatten_set)} → all flat at t{phase['flatten_done']}; "
                  f"never closed: {left or 'none'}")
            print(f"  orders the risk layer held back (by reason): {dict(blocks)}")
            print(f"  strategy book at the end                 : {r.book.qty} · kill tripped: {r.kill.tripped}")
            ok = (not into_halt and not over and not row.get("liquidated") and bot.rejects < 3
                  and any("manual flatten" in w for _, w in events)
                  and any("reset" in w for _, w in events) and not not_exits and not left)
            print("\nPASSED" if ok else "\nCHECK FAILED", "— no crash, no reject storm, limits held, "
                  "no order into a halt, only exits while the switch was on, the flatten finished")
            return 0 if ok else 1
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


if __name__ == "__main__":
    t0 = time.time()
    rc = asyncio.run(run())
    print(f"({time.time() - t0:.0f}s)")
    raise SystemExit(rc)
