"""A stand-in house desk for the LOCAL finale rehearsal (scripts/finale_local.sh).

    python -m research.seat2.local_desk ws://localhost:8798 300 logs/finale_local/events.jsonl

The hosted venue's desk is not in the engine. This one plays the rule the week-9 history
shows, so the bot's live path (websocket → on_print → grouping → order) can be checked
end to end — it does NOT test the rule (that is learnt from the history, not from here):
    a tell of 1–8 shares (IOC at the touch) every TELL_EVERY_S on a random symbol
    3 / 6 → half the time a large order the same way 3 ticks later; 4 / 5 → the other way
    1, 2, 7, 8 → a large order in a random direction
    large order: 5 × (15–20) shares, one per tick; then 5 orders back the other way
It also records, on the same clock, every print of the seat under test (TEAM_UNDER_TEST).
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import sys
import time

import websockets

DESK = "house_desk"
SEAT = os.environ.get("TEAM_UNDER_TEST", "6_rings_trader_2")
SYMBOLS = ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOGL", "META", "NFLX", "AMD"]
TELL_EVERY_S = float(os.environ.get("TELL_EVERY_S", "3.0"))


class Desk:
    def __init__(self, url: str, out: str) -> None:
        self.url, self.out = url, open(out, "a")
        self.touch: dict[str, tuple[float, float]] = {}
        self.busy: dict[str, float] = {}
        self.ws = None

    def log(self, **kw) -> None:
        self.out.write(json.dumps({"t": time.time(), **kw}) + "\n")
        self.out.flush()

    async def order(self, sym: str, side: str, qty: int) -> None:
        bid, ask = self.touch.get(sym, (None, None))
        if not bid or not ask:
            return
        px = round(ask * 1.003, 2) if side == "buy" else round(bid * 0.997, 2)
        await self.ws.send(json.dumps({"type": "place_order", "team_id": DESK, "symbol": sym,
                                       "side": side, "order_type": "ioc", "price": px,
                                       "quantity": qty}))

    async def episode(self, sym: str) -> None:
        q, side = random.randint(1, 8), random.choice([1, -1])
        if q in (3, 6):
            large = side if random.random() < 0.5 else 0
        elif q in (4, 5):
            large = -side if random.random() < 0.5 else 0
        else:
            large = random.choice([1, -1])
        name = {1: "buy", -1: "sell"}
        self.log(kind="tell", sym=sym, q=q, desk_side=side, large=large)
        await self.order(sym, name[side], q)
        if not large:
            return
        await asyncio.sleep(3.0)
        size = random.randint(15, 20)
        for _ in range(5):
            await self.order(sym, name[large], size)
            await asyncio.sleep(1.0)
        for _ in range(5):
            await self.order(sym, name[-large], size)
            await asyncio.sleep(1.0)

    async def listen(self) -> None:
        async for raw in self.ws:
            m = json.loads(raw)
            if m.get("type") == "book_snapshot" and m["bids"] and m["asks"]:
                self.touch[m["symbol"]] = (m["bids"][0][0], m["asks"][0][0])
            elif m.get("type") == "trade_execution" and SEAT in (m["buyer_id"], m["seller_id"]):
                self.log(kind="fill", sym=m["symbol"], qty=m["quantity"],
                         side="buy" if m["buyer_id"] == SEAT else "sell")

    async def run(self, secs: float) -> None:
        async with websockets.connect(self.url) as self.ws:
            await self.ws.send(json.dumps({"type": "handshake", "team_id": DESK, "role": "trader",
                                           "level": 1, "token": ""}))
            reader = asyncio.create_task(self.listen())
            await asyncio.sleep(8)
            t_end, tasks = time.time() + secs, []
            while time.time() < t_end:
                now = time.time()
                free = [s for s in SYMBOLS if self.busy.get(s, 0) < now]
                if free:
                    s = random.choice(free)
                    self.busy[s] = now + 14.0          # one episode at a time per symbol
                    tasks.append(asyncio.create_task(self.episode(s)))
                await asyncio.sleep(TELL_EVERY_S)
            await asyncio.gather(*tasks, return_exceptions=True)
            reader.cancel()


if __name__ == "__main__":
    random.seed(9)
    asyncio.run(Desk(sys.argv[1], sys.argv[3]).run(float(sys.argv[2])))
