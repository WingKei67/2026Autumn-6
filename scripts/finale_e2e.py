#!/usr/bin/env python
"""Finale end-to-end test on the REAL local exchange: two venues, desk stand-ins, NEWS, fees, drills.

    PYTHONPATH=engine:. python scripts/finale_e2e.py --history <week09_history> --headlines <practice.csv> \
        [--minutes 10] [--out research/phase5/results/e2e]

Topology (127.0.0.1 only; the script asserts it):
  primary   exchange.server.ExchangeServer in this process (week-10 finale scenario, GAME_WEEK=10), recording
            its tape to <out>/primary/ ; NEWS is broadcast through it.
  venue2    a second exchange (python -m exchange.server) on port+1, recording to <out>/venue2/.
  broker    the template broker quoting on both venues (EXCHANGE_URLS).
  desks     a "house_desk" client per venue replaying held-out week-9 sessions (primary 150.., venue2 160..),
            tells and large orders as marketable IOCs, 1 tick = 1 s, chained sessions for long runs.
  bot       python -m team.trader_finale_wk (or --bot <module>), TEAM_ID=e2e_finale, W8_VENUES=<port+1>, no token.
Script: pre-open -> open; fees (set on the venue AND announced as FEE_SCHEDULE): primary 200 bp, switched to
15 bp at 60 %; venue2 5 bp, killed at 30 % and restarted 5 s later at 200 bp; a flash_crash shock on the primary
at 70 %; the primary drops the bot's socket at 45 %; NEWS every --news-every s (held-out headlines, every 15th one sent twice with its id, every
20th followed 3 s later by a second headline on the same stock); the kill file 40 s before the end; close.
Scored from the two venues' TAPES: order_ack (accepted orders) and trade prints (fills), per venue.
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import pathlib
import subprocess
import sys
import time
from urllib.parse import urlparse

ROOT = pathlib.Path(__file__).resolve().parents[1]
PY = sys.executable
TEAM = "e2e_finale"
DEFAULT_BOT = "team.trader_finale_wk"
DESK = "house_desk"


def _env(port: int, extra: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ARENA_", "EXCHANGE_", "W8_", "FINALE_"))}
    env.update(PYTHONPATH="engine:.", EXCHANGE_URL=f"ws://127.0.0.1:{port}", ARENA_TOKEN="",
               SEASON_PERSIST="false", PYTHONUNBUFFERED="1", SEASON_DIR=str(ROOT / "season"))
    env.update(extra)
    for key in ("EXCHANGE_URL", "EXCHANGE_URLS"):
        for u in env.get(key, "").split(","):
            if u:
                assert urlparse(u).hostname in ("127.0.0.1", "localhost"), "local only"
    return env


def _tape_records(folder: pathlib.Path, venue: str) -> list[dict]:
    out = []
    for f in sorted(glob.glob(str(folder / "*.jsonl"))):
        for line in open(f):
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            m = r.get("msg") or {}
            m["_ts"], m["_tick"], m["_venue"] = r.get("ts"), r.get("tick"), venue
            out.append(m)
    return out


def say(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


async def timeline(out: pathlib.Path, team: str) -> None:
    """The demo's event timeline: real events read back from the bot's own decision log (nothing scripted)."""
    path, pos, buf, last_block, last_status = None, 0, "", {}, 0.0
    while True:
        await asyncio.sleep(0.5)
        if path is None:
            found = sorted(glob.glob(str(out / f"decisions_{team}_*.jsonl")))
            if not found:
                continue
            path = found[-1]
        with open(path, encoding="utf-8", errors="replace") as fh:
            fh.seek(pos)
            data = buf + fh.read()
            pos = fh.tell()
        lines = data.split("\n")
        buf = lines.pop()
        for line in lines:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            k, t = r.get("kind"), r.get("t", "")[:8]
            if k == "start":
                print(t, f"BOT START  team={r.get('team')} code={r.get('code')}", flush=True)
            elif k == "event" and r.get("event") in ("SESSION_OPEN", "SESSION_CLOSED", "FEE_SCHEDULE", "TRADING_HALT",
                                                     "TRADING_RESUMED", "SHOCK", "SSR_ON", "AUCTION_RESULT"):
                print(t, f"EVENT      {r.get('event')}: {str(r.get('msg'))[:90]}", flush=True)
            elif k == "finale" and r.get("what") == "news_in":
                print(t, f"NEWS       {r.get('symbol')}: {str(r.get('headline'))[:70]!r} -> {r.get('decision').upper()}"
                      f" ({str(r.get('why'))[:40]})", flush=True)
            elif k == "finale" and r.get("sent"):
                extra = f" tell {r.get('tell_qty')}{'B' if r.get('tell_side') == 1 else 'S'}" if r.get("what") == "desk" else ""
                print(t, f"{r.get('what').upper():10} {r.get('venue')}{extra} -> {r.get('side').upper()} {r.get('qty')} "
                      f"{r.get('symbol')} @ {r.get('price')} [{r.get('mode')}]", flush=True)
            elif k == "fill":
                print(t, f"FILL       {r.get('venue')} {r.get('side')} {r.get('qty')} {r.get('symbol')} @ {r.get('price')} "
                      f"fee {r.get('fee')} pos {r.get('pos')} session P&L {r.get('session_pnl')}", flush=True)
            elif k == "reject":
                print(t, f"REJECT     {r.get('venue')} {r.get('code')} {str(r.get('msg'))[:60]}", flush=True)
            elif k == "block":
                key = str(r.get("reason"))[:30]
                if r.get("ts", 0) - last_block.get(key, 0) > 15:
                    last_block[key] = r.get("ts", 0)
                    print(t, f"RISK BLOCK {r.get('venue')} {r.get('symbol')} {r.get('side')} {r.get('qty')}: {r.get('reason')}",
                          flush=True)
            elif k == "state" and r.get("ts", 0) - last_status >= 30:
                last_status = r.get("ts", 0)
                rk, fin = r.get("risk") or {}, r.get("finale") or {}
                print(t, f"STATUS     session P&L {rk.get('session_pnl')} · kill {rk.get('killed')} · reduce-only "
                      f"{rk.get('reduce_only')} · tells {fin.get('desk_tells')} views {fin.get('desk_views')} sent "
                      f"{fin.get('sent_desk')} · news {fin.get('news_in')} sent {fin.get('sent_news')} · positions "
                      f"{r.get('positions')}", flush=True)


async def main_async(a) -> dict:
    global TEAM
    TEAM = a.team
    out = pathlib.Path(a.out)
    for sub in ("primary", "venue2", "risk"):
        (out / sub).mkdir(parents=True, exist_ok=True)
    # The stand-in desk trades as a HOUSE account, like the real house desk (exempt from liquidation, house quota).
    os.environ.update(SEASON_DIR=str(ROOT / "season"), SEASON_PERSIST="false", GAME_WEEK="10",
                      EXCHANGE_PORT=str(a.port), MARKOUT="false", SESSIONS_DIR=str(out / "primary"),
                      HOUSE_TEAM_IDS=DESK)
    sys.path[:0] = [str(ROOT / "engine"), str(ROOT), str(ROOT / "research" / "phase5")]
    import pandas as pd
    import websockets
    from desk_tells import build_tells
    from exchange import config as xcfg
    from exchange.server import ExchangeServer
    from news_sentiment import TONE, normalize
    from shared.messages import SessionEvent
    from sklearn.model_selection import GroupShuffleSplit

    p2 = a.port + 1
    total = a.minutes * 60.0
    server = ExchangeServer()
    t0 = time.time()
    hist = pathlib.Path(a.history)

    def load_desk(sessions: list[int]):
        """Desk order groups of consecutive sessions, as one timeline (tick offsets chained), with labels."""
        groups, labels, off = [], {}, 0
        for s in sessions:
            tr = pd.read_parquet(hist / "trades" / f"session_{s:04d}.parquet")
            d = tr[(tr.buyer_id == DESK) | (tr.seller_id == DESK)].copy()
            d["side"] = (d.buyer_id == DESK).map({True: 1, False: -1})
            d["session"] = s
            tells, _ = build_tells(d[["session", "tick", "symbol", "price", "quantity", "side"]])
            for r in tells.itertuples(index=False):
                labels[(off + int(r.tick), r.symbol, int(r.side))] = int(r.label)
            g = d.groupby(["tick", "symbol", "side"]).quantity.sum().reset_index()
            g["tick"] += off
            groups.append(g)
            off += int(tr.tick.max()) + 1
        return pd.concat(groups, ignore_index=True), labels

    n_sess = int(total // 2900) + 1
    desk_primary = load_desk(list(range(150, 150 + n_sess)))
    desk_v2 = load_desk(list(range(160, 160 + n_sess)))
    hl = pd.read_csv(a.headlines)
    hl["y"] = hl.tone.map(TONE)
    hl["norm"] = [normalize(h) for h in hl.headline]
    _, te = next(GroupShuffleSplit(n_splits=1, test_size=0.3, random_state=0).split(hl.norm, hl.y, hl.norm))
    hl = hl.iloc[te].sample(frac=1.0, random_state=a.seed).reset_index(drop=True)

    logs = {n: open(out / f"{n}.log", "w") for n in ("venue2", "broker", "bot")}
    procs: dict[str, subprocess.Popen] = {}
    tells_sent: list[dict] = []
    news_sent: list[dict] = []
    up: list[int] = []
    drills: dict = {}

    def start_venue2(taker: float):
        return subprocess.Popen([PY, "-m", "exchange.server"], cwd=ROOT, stdout=logs["venue2"],
                                stderr=subprocess.STDOUT,
                                env=_env(p2, {"EXCHANGE_PORT": str(p2), "GAME_WEEK": "10", "SESSION_AUTOOPEN": "true",
                                              "MARKOUT": "false", "SESSIONS_DIR": str(out / "venue2"),
                                              "TEAM_ID": "venue2", "TAKER_FEE_RATE": str(taker),
                                              "HOUSE_TEAM_IDS": DESK}))

    async def _unused_teacher(port: int, *cmds):
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(json.dumps({"type": "handshake", "team_id": "e2e_teacher", "role": "teacher", "level": 1}))
            for c, params in cmds:
                await ws.send(json.dumps({"type": "teacher_command", "command": c, "params": params}))
                await asyncio.sleep(0.3)

    async def set_primary_fee(rate):
        xcfg.TAKER_FEE_RATE = rate                    # what the venue charges ...
        await server.announce_fee_schedule(None)      # ... and the FEE_SCHEDULE every client reads

    async with websockets.serve(server.handle_client, "127.0.0.1", a.port):
        loops = [asyncio.create_task(c) for c in (server._book_snapshot_loop(), server._leaderboard_loop(),
                                                  server._price_tick_loop())]
        procs["venue2"] = start_venue2(0.0005)
        await asyncio.sleep(2.0)
        procs["broker"] = subprocess.Popen([PY, "-m", "broker.broker"], cwd=ROOT, stdout=logs["broker"],
                                           stderr=subprocess.STDOUT,
                                           env=_env(a.port, {"TEAM_ID": "e2e_broker",
                                                             "EXCHANGE_URLS": f"ws://127.0.0.1:{a.port},ws://127.0.0.1:{p2}"}))
        # Another seat's bot (--bot team.trader_2) reads its venues from EXCHANGE_URLS, primary first
        seat_urls = {} if a.bot == DEFAULT_BOT else {
            "EXCHANGE_URLS": f"ws://127.0.0.1:{a.port},ws://127.0.0.1:{p2}"}
        procs["bot"] = subprocess.Popen([PY, "-m", a.bot], cwd=ROOT, stdout=logs["bot"],
                                        stderr=subprocess.STDOUT,
                                        env=_env(a.port, {"TEAM_ID": TEAM, "W8_VENUES": str(p2), **seat_urls,
                                                          "RISK_DIR": str(out / "risk"), "STRUCTLOG_DIR": str(out),
                                                          "TAPE_DIR": str(out),
                                                          **dict(kv.split("=", 1) for kv in a.bot_env)}))
        say(f"DRIVER     primary ws://127.0.0.1:{a.port} (in-process), venue2 ws://127.0.0.1:{p2}, broker, bot "
            f"TEAM_ID={TEAM} started; evidence -> {out}")
        tl = asyncio.create_task(timeline(out, TEAM)) if a.timeline else None
        for _ in range(60):                                   # pre-open: the bot connects before the open
            await asyncio.sleep(0.5)
            if TEAM in server.clients:
                break
        drills["connected_before_open"] = TEAM in server.clients and not server.session_open
        await server.open_session()
        say("DRIVER     session opened (pre-open -> opening auction -> continuous)")
        await asyncio.sleep(3.0)
        await set_primary_fee(0.02)
        say("DRIVER     primary fee 200 bp, venue2 5 bp (announced FEE_SCHEDULE)")
        await asyncio.sleep(a.warmup)
        t_run = time.time()

        async def desk_client(port: int, data, venue: str):
            groups, labels = data
            k0 = int(groups.tick.min()) + 300
            groups = groups[(groups.tick >= k0) & (groups.tick < k0 + int(total))]
            books: dict[str, tuple] = {}
            t_start = time.monotonic()
            i = 0
            rows = list(groups.itertuples(index=False))
            while i < len(rows):
                try:
                    async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                        await ws.send(json.dumps({"type": "handshake", "team_id": DESK, "role": "trader", "level": 1}))

                        async def reader():
                            async for raw in ws:
                                m = json.loads(raw)
                                if m.get("type") == "book_snapshot" and m.get("bids") and m.get("asks"):
                                    books[m["symbol"]] = (m["bids"][0][0], m["asks"][0][0])
                        rd = asyncio.create_task(reader())
                        while i < len(rows):
                            g = rows[i]
                            due = t_start + (g.tick - k0) * a.tick_s
                            await asyncio.sleep(max(0.0, due - time.monotonic()))
                            i += 1
                            q = books.get(g.symbol)
                            if not q:
                                continue
                            side = "buy" if g.side > 0 else "sell"
                            px = round(q[1] * 1.002, 2) if side == "buy" else round(q[0] * 0.998, 2)
                            await ws.send(json.dumps({"type": "place_order", "team_id": DESK, "symbol": g.symbol,
                                                      "side": side, "order_type": "ioc", "price": px,
                                                      "quantity": int(g.quantity)}))
                            if g.quantity <= 8:
                                tells_sent.append({"t": time.time(), "venue": venue, "symbol": g.symbol,
                                                   "side": int(g.side), "qty": int(g.quantity),
                                                   "label": labels.get((int(g.tick), g.symbol, int(g.side)), 0)})
                        rd.cancel()
                except (OSError, websockets.exceptions.ConnectionClosed):
                    await asyncio.sleep(1.0)                  # the venue restarts during the drill

        async def news_feed():
            listed = set(server.books)
            i = 0
            for j, r in enumerate(hl.itertuples(index=False)):
                if time.time() - t_run > total - 45:
                    break
                if r.symbol not in listed:
                    continue
                ev = {"symbol": r.symbol, "headline": r.headline, "source": r.source, "tick": server.tick, "id": r.id}
                await server._broadcast(SessionEvent(event="NEWS", message=r.headline, data=ev))
                news_sent.append({"t": time.time(), "symbol": r.symbol, "y": int(r.y), "id": r.id, "kind": "new"})
                i += 1
                if i % 15 == 0:                               # a duplicate (same id) 2 s later
                    await asyncio.sleep(2.0)
                    await server._broadcast(SessionEvent(event="NEWS", message=r.headline, data=ev))
                    news_sent.append({"t": time.time(), "symbol": r.symbol, "y": int(r.y), "id": r.id, "kind": "dup"})
                await asyncio.sleep(a.news_every)

        async def sample():
            while True:
                up.append(int(TEAM in server.clients))
                await asyncio.sleep(1.0)

        async def scenario():
            await asyncio.sleep(0.30 * total)
            procs["venue2"].terminate()
            procs["venue2"].wait(timeout=10)
            drills["venue2_killed_at_s"] = round(time.time() - t_run, 1)
            say("DRIVER     venue2 process killed (secondary venue outage drill)")
            await asyncio.sleep(5.0)
            procs["venue2"] = start_venue2(0.02)
            await asyncio.sleep(3.0)
            drills["venue2_restarted_at_s"] = round(time.time() - t_run, 1)
            say("DRIVER     venue2 restarted at 200 bp (bot must reconnect and switch to touch orders there)")
            await asyncio.sleep(max(0.0, 0.45 * total - (time.time() - t_run)))
            ws = server.clients.get(TEAM)
            t_drop = time.time()
            if ws is not None:
                await ws.close()
            while TEAM not in server.clients or server.clients.get(TEAM) is ws:
                await asyncio.sleep(0.1)
                if time.time() - t_drop > 60:
                    break
            drills["primary_reconnect_s"] = round(time.time() - t_drop, 2)
            say(f"DRIVER     primary dropped the bot's socket; bot back in {drills['primary_reconnect_s']} s")
            await asyncio.sleep(max(0.0, 0.55 * total - (time.time() - t_run)))
            await set_primary_fee(0.0015)
            drills["primary_fee_to_15bp_at_s"] = round(time.time() - t_run, 1)
            say("DRIVER     primary fee cut to 15 bp (dynamic FEE_SCHEDULE: bot switches to taking there)")
            kill_file = out / "risk" / f"KILL_{TEAM}"
            if a.kill_flatten:
                # Demo order: kill + flatten while the market trades (the risk layer never flattens into a halt or
                # before a resumed symbol's re-entry check), resume, then the shock.
                await asyncio.sleep(max(0.0, 0.62 * total - (time.time() - t_run)))
                kill_file.write_text("flatten")
                drills["kill_at"] = time.time()
                say("DRIVER     KILL FILE touched (with flatten): no new orders; the gate closes what our fills opened")
                await asyncio.sleep(max(0.0, 0.75 * total - (time.time() - t_run)))
                kill_file.unlink()
                drills["unkill_at"] = time.time()
                say("DRIVER     kill file removed: the risk layer resets, trading resumes")
                await asyncio.sleep(max(0.0, 0.80 * total - (time.time() - t_run)))
                await server.inject_shock("flash_crash")
                drills["flash_crash_at_s"] = round(time.time() - t_run, 1)
                say("DRIVER     flash_crash shock injected on the primary (circuit breakers / halts)")
                return
            await asyncio.sleep(max(0.0, 0.70 * total - (time.time() - t_run)))
            await server.inject_shock("flash_crash")
            drills["flash_crash_at_s"] = round(time.time() - t_run, 1)
            say("DRIVER     flash_crash shock injected on the primary (circuit breakers / halts)")
            if a.no_kill_drill:                               # a bot without the kill file
                return
            await asyncio.sleep(max(0.0, total - 40 - (time.time() - t_run)))
            (out / "risk" / f"KILL_{TEAM}").write_text("flatten" if a.kill_flatten else "kill switch drill")
            drills["kill_at"] = time.time()
            say(f"DRIVER     KILL FILE touched ({'with flatten' if a.kill_flatten else 'no flatten'}): "
                "no new orders may leave the bot")

        tasks = [asyncio.create_task(c) for c in (desk_client(a.port, desk_primary, "primary"),
                                                  desk_client(p2, desk_v2, "venue2"), news_feed(), sample(),
                                                  scenario())]
        await asyncio.sleep(total + 3)
        await server.close_session()
        drills["closed_at_s"] = round(time.time() - t_run, 1)
        say("DRIVER     session closed")
        if tl is not None:
            await asyncio.sleep(1.5)
            tl.cancel()
        await asyncio.sleep(3)
        for t in tasks + loops:
            t.cancel()
        prim_pf = server.portfolios.get(TEAM)
        prim = {"positions": {k: int(v) for k, v in (prim_pf.positions if prim_pf else {}).items() if v},
                "cash": prim_pf.cash if prim_pf else None,
                "fees_paid": getattr(prim_pf, "total_fees_paid", None)}
        for p in procs.values():
            p.terminate()
        for p in procs.values():
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
    for f in logs.values():
        f.close()

    # ── score from the tapes ───────────────────────────────────────────
    recs = _tape_records(out / "primary", "primary") + _tape_records(out / "venue2", "venue2")
    acks = [r for r in recs if r.get("type") == "order_ack" and r.get("team_id") == TEAM]
    fills = [r for r in recs if r.get("type") == "trade_execution" and TEAM in (r.get("buyer_id"), r.get("seller_id"))]
    rejects = [r for r in recs if r.get("type") == "order_reject" and r.get("team_id") == TEAM]

    def signed(rs, kind):
        if kind == "ack":
            return [(r["_ts"], r["_venue"], r["symbol"], r["quantity"] if r["side"] == "buy" else -r["quantity"]) for r in rs]
        return [(r["_ts"], r["_venue"], r["symbol"], r["quantity"] if r["buyer_id"] == TEAM else -r["quantity"]) for r in rs]

    def desk_score(rows, venue):
        k = n = nothing = 0
        for st in tells_sent:
            if st["venue"] != venue:
                continue
            net = sum(q for t, v, s, q in rows if v == venue and s == st["symbol"] and st["t"] <= t < st["t"] + 3 * a.tick_s)
            if net == 0:
                continue
            if st["label"] == 0:
                nothing += 1
                continue
            n += 1
            k += int((net > 0) == (st["label"] > 0))
        return {"tells_sent": sum(1 for s in tells_sent if s["venue"] == venue), "scored_moments": n, "correct": k,
                "hit_rate": round(k / n, 4) if n else None, "orders_on_nothing_tells": nothing}

    def news_score(rows):
        nk = nn = nd = nneu = nneu_t = 0
        lat = []
        for ev in news_sent:
            if ev["kind"] != "new":
                continue
            win = [(t, q) for t, v, s, q in rows if v == "primary" and s == ev["symbol"] and ev["t"] <= t < ev["t"] + 60.0
                   and t < (min([x["t"] for x in news_sent if x["kind"] == "new" and x["symbol"] == ev["symbol"]
                                 and x["t"] > ev["t"]] + [1e18]))]
            net = sum(q for _, q in win)
            if ev["y"] == 0:
                nneu += 1
                nneu_t += int(bool(win))
            else:
                nd += 1
                if net:
                    nn += 1
                    nk += int((net > 0) == (ev["y"] > 0))
                    lat.append(min(t for t, _ in win) - ev["t"])
        lat.sort()
        return {"directional": nd, "traded_directional": nn, "correct": nk, "accuracy": round(nk / nn, 4) if nn else None,
                "neutral": nneu, "neutral_traded_rate": round(nneu_t / nneu, 4) if nneu else None,
                "reaction_s_p50": round(lat[len(lat) // 2], 3) if lat else None,
                "reaction_s_p95": round(lat[int(0.95 * (len(lat) - 1))], 3) if lat else None}

    A, F = signed(acks, "ack"), signed(fills, "fill")
    fee_paid = sum(r.get("fee", 0.0) for r in fills if r.get("taker_id") == TEAM)
    rebates = sum(r.get("maker_rebate", 0.0) for r in fills if r.get("maker_id") == TEAM)
    # P&L path from the bot's own state lines (risk.session_pnl: our fills' cash flow + marks - fees)
    pnl = []
    for f in sorted(glob.glob(str(out / f"decisions_{TEAM}_*.jsonl"))):
        for line in open(f):
            r = json.loads(line)
            if r.get("kind") == "state" and r.get("risk"):
                pnl.append(r["risk"].get("session_pnl", 0.0))
    peak, mdd = 0.0, 0.0
    for v in pnl:
        peak = max(peak, v)
        mdd = max(mdd, peak - v)
    kill_at = drills.pop("kill_at", None)
    unkill_at = drills.pop("unkill_at", None)
    bot_log = (out / "bot.log").read_text(errors="replace")
    res = {
        "setup": {"minutes": a.minutes, "venues": ["primary (in-process)", f"venue2 :{p2} (process)"],
                  "fees": "primary 200 bp -> 15 bp at 60 %; venue2 5 bp -> 200 bp after its restart at 30 %",
                  "news_every_s": a.news_every},
        "effective_taker_bp_by_venue": {v: sorted({round(1e4 * r["fee"] / (r["price"] * r["quantity"]), 1)
                                                   for r in fills if r["_venue"] == v and r.get("taker_id") == TEAM
                                                   and r.get("fee")}) for v in ("primary", "venue2")},
        "drills": drills,
        "uptime_primary_pct": round(100 * sum(up) / max(1, len(up)), 1),
        "orders_acked": {"primary": sum(1 for r in acks if r["_venue"] == "primary"),
                         "venue2": sum(1 for r in acks if r["_venue"] == "venue2")},
        "fills": {"primary": sum(1 for r in fills if r["_venue"] == "primary"),
                  "venue2": sum(1 for r in fills if r["_venue"] == "venue2")},
        "rejects_by_code": {c: sum(1 for r in rejects if r.get("code") == c) for c in {r.get("code") for r in rejects}},
        "acks_after_kill": sum(1 for r in acks if kill_at and r["_ts"] > kill_at + 0.5
                               and (unkill_at is None or r["_ts"] < unkill_at)),
        "kill_window_fills": [(r["_venue"], r["symbol"], "buy" if r["buyer_id"] == TEAM else "sell", r["quantity"])
                              for r in fills if kill_at and unkill_at and kill_at < r["_ts"] < unkill_at],
        "desk_by_acks": {"primary": desk_score(A, "primary"), "venue2": desk_score(A, "venue2")},
        "desk_by_fills": {"primary": desk_score(F, "primary"), "venue2": desk_score(F, "venue2")},
        "news_by_acks": news_score(A), "news_by_fills": news_score(F),
        "news_duplicates_sent": sum(1 for e in news_sent if e["kind"] == "dup"),
        "futures": {"arena10_acks": sum(1 for r in acks if str(r.get("symbol", "")).startswith("ARENA")),
                    "arena10_fills": sum(1 for r in fills if str(r.get("symbol", "")).startswith("ARENA")),
                    "margin_or_liquidation_events_ours": [r.get("event") for r in recs
                                                          if r.get("type") in ("session_event", "private_event")
                                                          and any(w in str(r.get("event", "")).upper()
                                                                  for w in ("MARGIN", "LIQUIDAT"))
                                                          and (r.get("data") or {}).get("team_id", r.get("team_id")) == TEAM],
                    "margin_or_liquidation_events_others": sorted({f'{r.get("event")}:{(r.get("data") or {}).get("team_id")}'
                                                                   for r in recs if "LIQUIDAT" in str(r.get("event", "")).upper()
                                                                   and (r.get("data") or {}).get("team_id") != TEAM})},
        "fees_paid": round(fee_paid, 2), "rebates": round(rebates, 2),
        "session_pnl_final": round(pnl[-1], 2) if pnl else None, "session_pnl_max_drawdown": round(mdd, 2),
        "primary_end": prim,
        "bot_log": {"tracebacks": bot_log.count("Traceback"), "critical": bot_log.count("CRITICAL"),
                    "loop_died": bot_log.count("FINALE LOOP DIED"), "risk_kill": bot_log.count("KILL SWITCH ON")},
    }
    (out / "e2e.json").write_text(json.dumps(res, indent=2, default=float))
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", required=True)
    ap.add_argument("--headlines", required=True)
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--tick-s", type=float, default=1.0)
    ap.add_argument("--news-every", type=float, default=20.0)
    ap.add_argument("--warmup", type=float, default=8.0)
    ap.add_argument("--port", type=int, default=8911)
    ap.add_argument("--out", default=str(ROOT / "research/phase5/results/e2e"))
    ap.add_argument("--team", default="e2e_finale")
    ap.add_argument("--seed", type=int, default=2, help="headline order (desk sessions are fixed: 150.. / 160..)")
    ap.add_argument("--bot-env", action="append", default=[], metavar="KEY=VALUE", help="extra env for the bot")
    ap.add_argument("--timeline", action="store_true", help="print the live event timeline (demo)")
    ap.add_argument("--kill-flatten", action="store_true", help="the kill drill also flattens (demo)")
    ap.add_argument("--bot", default=DEFAULT_BOT, help="bot module to run (e.g. team.trader_2 for seat 2)")
    ap.add_argument("--no-kill-drill", action="store_true", help="skip the kill-file drill (bots without one)")
    a = ap.parse_args()
    print(json.dumps(asyncio.run(main_async(a)), indent=1, default=float))


if __name__ == "__main__":
    main()
