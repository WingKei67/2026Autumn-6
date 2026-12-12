#!/usr/bin/env python
"""Finale rehearsal on the REAL local exchange (offline): the finale bot as its own process, over a socket.

    PYTHONPATH=engine:. python scripts/finale_rehearsal.py --history /path/to/week09_history \
        --headlines /path/to/finale_headlines_practice.csv [--minutes 6] [--session 150]

What runs (all on 127.0.0.1; the script refuses anything else):
  * exchange.server.ExchangeServer in this process, week-10 finale scenario (GAME_WEEK=10: ARENA-10 listed,
    shorts, circuit breakers, cancel fees), its book / leaderboard / price loops;
  * the template broker (python -m broker.broker) for two-sided books;
  * a stand-in house desk: a client trading as "house_desk" that replays a HELD-OUT week-9 session's desk orders
    (tells and large orders, sizes and sides as recorded, 1 tick = 1 s) as marketable IOCs, so the venue
    broadcasts real prints with buyer_id / seller_id = house_desk;
  * NEWS: held-out practice headlines broadcast as session_event NEWS by the server every --news-every seconds;
  * the finale bot: python -m team.trader_finale_wk, TEAM_ID=rehearsal_finale, no token, no secondary venues.
Drills: at half time the server drops the bot's socket (reconnect); 40 s before the end the kill file is
touched (the bot must go quiet). Everything is scored from what the EXCHANGE received (its order handler).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import subprocess
import sys
import time
from urllib.parse import urlparse

ROOT = pathlib.Path(__file__).resolve().parents[1]
PY = sys.executable
TEAM = "rehearsal_finale"
DESK = "house_desk"


def _env(port: int, extra: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ARENA_", "EXCHANGE_", "W8_", "FINALE_"))}
    env.update(PYTHONPATH="engine:.", EXCHANGE_URL=f"ws://127.0.0.1:{port}", ARENA_TOKEN="", W8_VENUES="",
               SEASON_PERSIST="false", PYTHONUNBUFFERED="1")
    env.update(extra)
    host = urlparse(env["EXCHANGE_URL"]).hostname
    assert host in ("127.0.0.1", "localhost"), "rehearsal must never dial the hosted arena"
    return env


async def main_async(a) -> dict:
    os.environ.update(SEASON_DIR=str(ROOT / "season"), SEASON_PERSIST="false", GAME_WEEK="10",
                      EXCHANGE_PORT=str(a.port), MARKOUT="false")
    sys.path[:0] = [str(ROOT / "engine"), str(ROOT), str(ROOT / "research" / "phase5")]
    import pandas as pd
    import websockets
    from desk_tells import build_tells
    from exchange.server import ExchangeServer
    from news_sentiment import TONE, normalize
    from shared.messages import SessionEvent
    from sklearn.model_selection import GroupShuffleSplit

    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    server = ExchangeServer()
    orders: list[dict] = []
    t_zero = time.monotonic()
    orig = server._handle_place_order

    async def recording(ws, msg, team_id):
        orders.append({"t": time.monotonic() - t_zero, "team": team_id, "symbol": msg.symbol, "side": msg.side,
                       "qty": msg.quantity, "type": msg.order_type, "price": msg.price})
        return await orig(ws, msg, team_id)
    server._handle_place_order = recording

    # held-out desk session and practice headlines
    trades = pd.read_parquet(pathlib.Path(a.history) / "trades" / f"session_{a.session:04d}.parquet")
    desk = trades[(trades.buyer_id == DESK) | (trades.seller_id == DESK)].copy()
    desk["side"] = (desk.buyer_id == DESK).map({True: 1, False: -1})
    tells, _ = build_tells(desk.assign(session=a.session)[["session", "tick", "symbol", "price", "quantity", "side"]])
    groups = (desk.groupby(["tick", "symbol", "side"]).quantity.sum().reset_index())
    k0 = int(a.start_tick)
    n_ticks = int(a.minutes * 60)
    groups = groups[(groups.tick >= k0) & (groups.tick < k0 + n_ticks)]
    hl = pd.read_csv(a.headlines)
    hl["y"] = hl.tone.map(TONE)
    hl["norm"] = [normalize(h) for h in hl.headline]
    _, te = next(GroupShuffleSplit(n_splits=1, test_size=0.3, random_state=0).split(hl.norm, hl.y, hl.norm))
    hl = hl.iloc[te].sample(frac=1.0, random_state=1).reset_index(drop=True)

    logs = {n: open(out / f"{n}.log", "w") for n in ("broker", "bot")}
    procs = {}
    sent_tells: list[dict] = []
    sent_news: list[dict] = []
    up_samples: list[int] = []
    drills: dict = {}

    async with websockets.serve(server.handle_client, "127.0.0.1", a.port):
        loops = [asyncio.create_task(c) for c in (server._book_snapshot_loop(), server._leaderboard_loop(),
                                                  server._price_tick_loop())]
        await server.open_session()
        procs["broker"] = subprocess.Popen([PY, "-m", "broker.broker"], cwd=ROOT, stdout=logs["broker"],
                                           stderr=subprocess.STDOUT,
                                           env=_env(a.port, {"TEAM_ID": "rehearsal_broker"}))
        risk_dir = out / "risk"
        risk_dir.mkdir(exist_ok=True)
        procs["bot"] = subprocess.Popen([PY, "-m", "team.trader_finale_wk"], cwd=ROOT, stdout=logs["bot"],
                                        stderr=subprocess.STDOUT,
                                        env=_env(a.port, {"TEAM_ID": TEAM, "RISK_DIR": str(risk_dir),
                                                          "STRUCTLOG_DIR": str(out), "TAPE_DIR": str(out)}))
        # wait for continuous trading, both clients and two-sided books
        for _ in range(240):
            await asyncio.sleep(0.5)
            if server.session_open and TEAM in server.clients and "rehearsal_broker" in server.clients:
                break
        await asyncio.sleep(a.warmup)

        async def house_desk():
            books: dict[str, tuple] = {}
            async with websockets.connect(f"ws://127.0.0.1:{a.port}") as ws:
                await ws.send(json.dumps({"type": "handshake", "team_id": DESK, "role": "trader", "level": 1}))

                async def reader():
                    async for raw in ws:
                        m = json.loads(raw)
                        if m.get("type") == "book_snapshot" and m.get("bids") and m.get("asks"):
                            books[m["symbol"]] = (m["bids"][0][0], m["asks"][0][0])
                rd = asyncio.create_task(reader())
                t_start = time.monotonic()
                await asyncio.sleep(2.0)
                for g in groups.itertuples(index=False):
                    due = t_start + 2.0 + (g.tick - k0) * a.tick_s
                    await asyncio.sleep(max(0.0, due - time.monotonic()))
                    q = books.get(g.symbol)
                    if not q:
                        continue
                    side = "buy" if g.side > 0 else "sell"
                    px = round(q[1] * 1.002, 2) if side == "buy" else round(q[0] * 0.998, 2)
                    await ws.send(json.dumps({"type": "place_order", "team_id": DESK, "symbol": g.symbol,
                                              "side": side, "order_type": "ioc", "price": px,
                                              "quantity": int(g.quantity)}))
                    if g.quantity <= 8:
                        sent_tells.append({"t": time.monotonic() - t_zero, "tick": int(g.tick), "symbol": g.symbol,
                                           "side": int(g.side), "qty": int(g.quantity)})
                rd.cancel()

        async def news_feed():
            await asyncio.sleep(5.0)
            listed = set(server.books)
            i = 0
            for r in hl.itertuples(index=False):
                if r.symbol not in listed:
                    continue
                if time.monotonic() - t_zero > a.minutes * 60 + 30:
                    break
                await server._broadcast(SessionEvent(event="NEWS", message=r.headline,
                                                     data={"symbol": r.symbol, "headline": r.headline,
                                                           "source": r.source, "tick": i, "id": r.id}))
                sent_news.append({"t": time.monotonic() - t_zero, "symbol": r.symbol, "y": int(r.y)})
                i += 1
                await asyncio.sleep(a.news_every)

        async def uptime():
            while True:
                up_samples.append(int(TEAM in server.clients))
                await asyncio.sleep(1.0)

        async def drills_task():
            half = a.minutes * 60 / 2
            await asyncio.sleep(half)
            ws = server.clients.get(TEAM)
            t_drop = time.monotonic()
            if ws is not None:
                await ws.close()
            while TEAM not in server.clients or server.clients.get(TEAM) is ws:
                await asyncio.sleep(0.1)
                if time.monotonic() - t_drop > 60:
                    break
            drills["reconnect_s"] = round(time.monotonic() - t_drop, 2)
            await asyncio.sleep(max(0.0, a.minutes * 60 - half - 40 - drills["reconnect_s"]))
            (risk_dir / f"KILL_{TEAM}").write_text("kill switch drill")
            drills["kill_at_s"] = round(time.monotonic() - t_zero, 2)

        tasks = [asyncio.create_task(c) for c in (house_desk(), news_feed(), uptime(), drills_task())]
        await asyncio.sleep(a.minutes * 60 + 5)
        for t in tasks + loops:
            t.cancel()
        final_pos = dict(server.portfolios[TEAM].positions) if TEAM in server.portfolios else {}
        final_cash = server.portfolios[TEAM].cash if TEAM in server.portfolios else None
        for p in procs.values():
            p.terminate()
        for p in procs.values():
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
    for f in logs.values():
        f.close()

    # ── score from the exchange's view ──────────────────────────────────
    lab = {(int(r.tick), r.symbol, int(r.side)): int(r.label) for r in tells.itertuples(index=False)}
    mine = [o for o in orders if o["team"] == TEAM]
    k_right = n_scored = n_nothing = 0
    for st in sent_tells:
        net = sum((o["qty"] if o["side"] == "buy" else -o["qty"]) for o in mine
                  if o["symbol"] == st["symbol"] and st["t"] <= o["t"] < st["t"] + 3 * a.tick_s)
        label = lab.get((st["tick"], st["symbol"], st["side"]), 0)
        if net == 0:
            continue
        if label == 0:
            n_nothing += 1
            continue
        n_scored += 1
        k_right += int((net > 0) == (label > 0))
    nk = nn = n_dir = n_neu = n_neu_traded = 0
    lat = []
    for ev in sent_news:
        hits = [o for o in mine if o["symbol"] == ev["symbol"] and ev["t"] <= o["t"] < ev["t"] + 10.0]
        net = sum((o["qty"] if o["side"] == "buy" else -o["qty"]) for o in hits)
        if ev["y"] == 0:
            n_neu += 1
            n_neu_traded += int(bool(hits))
        else:
            n_dir += 1
            if net != 0:
                nn += 1
                nk += int((net > 0) == (ev["y"] > 0))
                lat.append(min(o["t"] for o in hits) - ev["t"])
    kill_t = drills.get("kill_at_s")
    after_kill = [o for o in mine if kill_t is not None and o["t"] > kill_t + 1.0]
    res = {
        "setup": {"minutes": a.minutes, "desk_session": a.session, "start_tick": k0, "tick_s": a.tick_s,
                  "news_every_s": a.news_every, "scenario": "season/week10.json (GAME_WEEK=10)"},
        "uptime_pct": round(100 * sum(up_samples) / max(1, len(up_samples)), 1),
        "drills": drills,
        "orders_total_bot": len(mine), "orders_after_kill": len(after_kill),
        "desk": {"tells_sent": len(sent_tells), "scored_moments": n_scored, "correct": k_right,
                 "hit_rate": round(k_right / n_scored, 4) if n_scored else None, "orders_on_nothing_tells": n_nothing},
        "news": {"headlines": len(sent_news), "directional": n_dir, "traded_directional": nn, "correct": nk,
                 "accuracy": round(nk / nn, 4) if nn else None, "neutral": n_neu,
                 "neutral_traded_rate": round(n_neu_traded / n_neu, 4) if n_neu else None,
                 "reaction_s_median": round(sorted(lat)[len(lat) // 2], 3) if lat else None},
        "futures": {"arena10_orders": sum(1 for o in mine if o["symbol"].startswith("ARENA")),
                    "final_arena10_position": int(final_pos.get("ARENA10", 0))},
        "final_positions": {k: int(v) for k, v in final_pos.items() if v}, "final_cash": final_cash,
    }
    (out / "rehearsal.json").write_text(json.dumps(res, indent=2))
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", required=True)
    ap.add_argument("--headlines", required=True)
    ap.add_argument("--session", type=int, default=150)
    ap.add_argument("--start-tick", type=int, default=300)
    ap.add_argument("--minutes", type=float, default=6.0)
    ap.add_argument("--tick-s", type=float, default=1.0)
    ap.add_argument("--news-every", type=float, default=12.0)
    ap.add_argument("--warmup", type=float, default=8.0)
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--out", default=str(ROOT / "research/phase5/results/rehearsal"))
    a = ap.parse_args()
    print(json.dumps(asyncio.run(main_async(a)), indent=1))


if __name__ == "__main__":
    main()
