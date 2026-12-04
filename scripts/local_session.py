#!/usr/bin/env python
"""Drive a LOCAL exchange through one week's scenario, as the teacher would.

Connects to a local venue as the teacher role (local play has no auth), sets
the week (its scenario file under season/: events, IPO, flags, lead-lag
links), opens the session, keeps it open for --minutes and closes it. Run the
exchange and the bot first; this script is the third terminal.

    EXCHANGE_PORT=8899 SEASON_DIR=season SEASON_PERSIST=false \\
        PYTHONPATH=engine:. python -m exchange.server              # 1
    EXCHANGE_URL=ws://localhost:8899 ARENA_TOKEN= TEAM_ID=local_w10 \\
        PYTHONPATH=engine:. python -m team.trader_w10              # 2
    PYTHONPATH=engine:. python scripts/local_session.py --url ws://localhost:8899 --week 8 --minutes 15

Refuses anything but a localhost URL: this must never steer the hosted arena.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from urllib.parse import urlparse

import websockets


async def drive(url: str, week: int, minutes: float, shocks: list[tuple[float, str]]) -> None:
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "handshake", "team_id": "local_teacher",
                                  "role": "teacher", "level": 1}))

        async def cmd(command: str, **params) -> None:
            await ws.send(json.dumps({"type": "teacher_command", "command": command,
                                      "params": params}))
            print(time.strftime("%H:%M:%S"), "CMD", command, params or "")

        async def drain() -> None:
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("type") in ("command_ack", "error"):
                    print(time.strftime("%H:%M:%S"), msg.get("type"), msg.get("detail") or msg.get("message"))

        reader = asyncio.create_task(drain())
        await cmd("set_week", week=week)
        await asyncio.sleep(2)
        await cmd("open_session")
        t0 = time.monotonic()
        for at, shock in sorted(shocks):
            await asyncio.sleep(max(0.0, t0 + at - time.monotonic()))
            await cmd("inject_shock", shock_id=shock)
        await asyncio.sleep(max(0.0, t0 + 60 * minutes - time.monotonic()))
        await cmd("close_session")
        await asyncio.sleep(3)
        reader.cancel()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", default="ws://localhost:8899")
    ap.add_argument("--week", type=int, default=8)
    ap.add_argument("--minutes", type=float, default=15.0)
    ap.add_argument("--shock", action="append", default=[], metavar="SECONDS:SHOCK_ID",
                    help="also inject a shock this many seconds after the open (repeatable)")
    args = ap.parse_args()
    host = urlparse(args.url).hostname or ""
    if host not in ("localhost", "127.0.0.1", "::1"):
        ap.error(f"{args.url}: local venues only")
    shocks = [(float(s.split(":", 1)[0]), s.split(":", 1)[1]) for s in args.shock]
    asyncio.run(drive(args.url, args.week, args.minutes, shocks))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
