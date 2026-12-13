"""Offline replay of the finale bot on held-out course data — the actual bot code path, no exchange.

    python research/phase5/replay_finale.py /path/to/week09_history /path/to/finale_headlines_practice.csv \
        [--sessions 140-199] [--out research/phase5/results/replay_finale.json]

Desk tells: every book row and every print of a held-out week-9 session (sessions 140-199 were never used to
fit the size rule) is turned into the wire frames the venue sends (book_snapshot, trade_execution) and fed to
FinaleBot.handle_frame, tick by tick, on a replay clock (1 tick = 1 s, as on the finale venue). After each tick
the bot's finale loop runs once (finale_step) and every order it sends is captured from its socket. The score
follows the course's description of Part A: for each tell that announces a large desk order (label from
desk_tells.build_tells), the direction of OUR net orders on that symbol in the 3 ticks after the tell
(the large order starts at tick +3) against the large order's side. Net zero = no view, not counted.

News: the held-out practice headlines (the grouped 30 % test split of news_sentiment.py, templates never seen
in training) are sent as session_event NEWS frames; we score the side of the bot's order against the tone,
and the share of neutral headlines it traded. Futures: ARENA10 books are fed as asset_type "future"; any
ARENA10 order is a failure.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import pathlib
import sys
import time

import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "engine"), str(ROOT / "scripts"), str(ROOT / "research" / "phase5")]
os.environ.setdefault("STRUCTLOG", "0")
os.environ.setdefault("TAPE", "0")

import profile_hot_path as ph  # noqa: E402
from desk_tells import build_tells, wilson  # noqa: E402
from news_sentiment import TONE, normalize  # noqa: E402
from sklearn.model_selection import GroupShuffleSplit  # noqa: E402
from trader import config  # noqa: E402

import team.finale_wk as fin  # noqa: E402
import team.trader_finale_wk as tf  # noqa: E402

WINDOW_TICKS = 3


class _WS:
    def __init__(self, clock) -> None:
        self.clock = clock
        self.sent: list[tuple[float, dict]] = []

    async def send(self, raw: str) -> None:
        self.sent.append((self.clock(), json.loads(raw)))


def make_bot(clock):
    config.TEAM_ID = "replay_seat"
    restore = ph.install_clock(clock)
    saved = {m: m.time for m in (fin, tf)}
    for m in saved:
        m.time = ph._TimeShim(clock)
    owner = tf.FinaleTrader()
    owner.risk.clock = clock
    bot = tf.FinaleBot(owner, [])
    from collections import deque
    bot._pending_news = deque()
    bot._ws = _WS(clock)
    bot._session_open, bot.auction = True, False
    bot.portfolio.cash = 150_000.0
    owner.books_ready = True
    bot.risk.on_connect(tf.PRIMARY)
    bot.risk.set_start_nw(150_000.0)

    def undo():
        restore()
        for m, t in saved.items():
            m.time = t
    return bot, owner, undo


def book_frame(r) -> str:
    bids = [] if not (r.bid1 == r.bid1) else [[float(r.bid1), float(r.bid_qty1 or 1)]]
    asks = [] if not (r.ask1 == r.ask1) else [[float(r.ask1), float(r.ask_qty1 or 1)]]
    mid = (bids[0][0] + asks[0][0]) / 2 if bids and asks else float(r.mark)
    spread = (asks[0][0] - bids[0][0]) if bids and asks else 0.0
    return json.dumps({"type": "book_snapshot", "symbol": r.symbol, "bids": bids, "asks": asks,
                       "mid_price": mid, "spread": spread, "ref_price": float(r.mark),
                       "asset_type": "future" if r.symbol.startswith("ARENA") else "equity"})


def trade_frame(i: int, r) -> str:
    return json.dumps({"type": "trade_execution", "trade_id": f"r{i}", "symbol": r.symbol, "price": float(r.price),
                       "quantity": int(r.quantity), "buyer_id": r.buyer_id, "seller_id": r.seller_id,
                       "aggressor": r.aggressor, "fee": 0.0})


async def replay_session(root: pathlib.Path, s: int) -> dict:
    books = pd.read_parquet(root / "books" / f"session={s:04d}")
    trades = pd.read_parquet(root / "trades" / f"session_{s:04d}.parquet")
    clock = ph.ReplayClock()
    base = clock.t
    bot, owner, undo = make_bot(clock)
    try:
        bt = books.groupby("tick")
        tt = {k: g for k, g in trades.groupby("tick")}
        n = 0
        t0 = time.perf_counter()
        for k, g in bt:
            clock.t = base + k
            for r in g.itertuples(index=False):
                await bot.handle_frame(book_frame(r))
            for r in tt.get(k, pd.DataFrame()).itertuples(index=False):
                n += 1
                await bot.handle_frame(trade_frame(n, r))
            clock.t = base + k + 0.2
            await bot.finale_step()
        wall = time.perf_counter() - t0
        orders = [(int(math.floor(t - base)), o) for t, o in bot._ws.sent if o.get("type") == "place_order"]
        return {"session": s, "orders": orders, "fin": dict(bot.fin), "stats": dict(owner.brain.stats),
                "blocks": dict(bot.risk.n_blocked), "wall_s": wall, "frames": len(books) + len(trades)}
    finally:
        undo()


def score_desk(root: pathlib.Path, sessions: list[int], runs: list[dict]) -> dict:
    import duckdb
    con = duckdb.connect()
    files = ",".join(f"'{root}/trades/session_{s:04d}.parquet'" for s in sessions)
    desk = con.execute(f"""SELECT session, tick, symbol, price, quantity,
            CASE WHEN buyer_id = 'house_desk' THEN 1 ELSE -1 END AS side
            FROM read_parquet([{files}]) WHERE buyer_id = 'house_desk' OR seller_id = 'house_desk'""").df()
    tells, _ = build_tells(desk)
    by_s = {r["session"]: r for r in runs}
    k_right = n_scored = n_nothing_traded = 0
    per_session = []
    lat = []
    for s, g in tells.groupby("session"):
        net: dict[tuple[str, int], int] = {}
        for tick, o in by_s[s]["orders"]:
            if o["symbol"].startswith("ARENA"):
                continue
            net[(o["symbol"], tick)] = net.get((o["symbol"], tick), 0) + (o["quantity"] if o["side"] == "buy" else -o["quantity"])
        kr = ns = 0
        for t in g.itertuples(index=False):
            v = sum(net.get((t.symbol, t.tick + d), 0) for d in range(WINDOW_TICKS))
            if v == 0:
                continue
            if t.label == 0:
                n_nothing_traded += 1
                continue
            ns += 1
            kr += int(np.sign(v) == t.label)
        k_right += kr
        n_scored += ns
        per_session.append(kr / ns if ns else float("nan"))
    lo, hi = wilson(k_right, n_scored)
    ps = np.array(per_session)
    return {"sessions": len(sessions), "scored_moments": n_scored, "correct": k_right,
            "hit_rate": round(k_right / n_scored, 4) if n_scored else None, "ci95": [round(lo, 4), round(hi, 4)],
            "moments_per_session_mean": round(n_scored / len(sessions), 1),
            "per_session_hit_rate_min": round(float(np.nanmin(ps)), 4),
            "per_session_hit_rate_median": round(float(np.nanmedian(ps)), 4),
            "orders_on_nothing_tells": n_nothing_traded,
            "arena10_orders": sum(1 for r in runs for _, o in r["orders"] if o["symbol"].startswith("ARENA"))}


async def replay_news(csv: pathlib.Path) -> dict:
    df = pd.read_csv(csv)
    df["y"] = df.tone.map(TONE)
    df["norm"] = [normalize(h) for h in df.headline]
    _, te = next(GroupShuffleSplit(n_splits=1, test_size=0.3, random_state=0).split(df.norm, df.y, df.norm))
    test = df.iloc[te]
    clock = ph.ReplayClock()
    bot, owner, undo = make_bot(clock)
    owner.cfg.news_max_per_min = 10_000                       # the replay sends 320 headlines in a few minutes
    # NOTE: the news model shipped in team/models was fitted on all 1,000 practice rows, so it has SEEN these
    # templates; the honest unseen-template figures are research/phase5/results/news_sentiment.json. This replay
    # checks the live path: parsing, symbol mapping, decision, order side, latency.
    try:
        syms = sorted(df.symbol.unique())
        for sym in syms:
            await bot.handle_frame(json.dumps({"type": "book_snapshot", "symbol": sym, "bids": [[99.9, 50]],
                                               "asks": [[100.1, 50]], "mid_price": 100.0, "spread": 0.2,
                                               "ref_price": 100.0}))
        res = []
        for i, r in enumerate(test.itertuples(index=False)):
            clock.t += 5.0
            await bot.handle_frame(json.dumps({"type": "book_snapshot", "symbol": r.symbol, "bids": [[99.9, 50]],
                                               "asks": [[100.1, 50]], "mid_price": 100.0, "spread": 0.2,
                                               "ref_price": 100.0}))
            before = len(bot._ws.sent)
            t0 = time.perf_counter()
            await bot.handle_frame(json.dumps({"type": "session_event", "event": "NEWS", "message": r.headline,
                                               "data": {"symbol": r.symbol, "headline": r.headline,
                                                        "source": r.source, "tick": i * 5, "id": r.id}}))
            await bot.finale_step()
            us = (time.perf_counter() - t0) * 1e6
            sent = [o for _, o in bot._ws.sent[before:] if o.get("type") == "place_order"]
            side = 0 if not sent else (1 if sent[0]["side"] == "buy" else -1)
            res.append((r.y, side, us, bool(sent and sent[0]["symbol"] == r.symbol)))
        y = np.array([a for a, *_ in res]); d = np.array([b for _, b, *_ in res])
        dmask = y != 0
        traded = (d != 0) & dmask
        k = int((d[traded] == y[traded]).sum()); n = int(traded.sum())
        lo, hi = wilson(k, n)
        return {"headlines": len(test), "directional": int(dmask.sum()), "traded_directional": n,
                "correct": k, "accuracy": round(k / n, 4) if n else None, "ci95": [round(lo, 4), round(hi, 4)],
                "neutral": int((~dmask).sum()), "neutral_traded_rate": round(float((d[~dmask] != 0).mean()), 4),
                "symbol_mapping_ok": all(m for *_, m in res if _[1] != 0) if res else None,
                "decision_plus_send_us_p50": round(float(np.median([u for *_, u, _m in res])), 1),
                "decision_plus_send_us_p99": round(float(np.quantile([u for *_, u, _m in res], .99)), 1)}
    finally:
        undo()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("history", type=pathlib.Path)
    ap.add_argument("headlines", type=pathlib.Path)
    ap.add_argument("--sessions", default="140-199")
    ap.add_argument("--out", type=pathlib.Path, default=ROOT / "research/phase5/results/replay_finale.json")
    a = ap.parse_args()
    lo, hi = (int(x) for x in a.sessions.split("-"))
    sessions = list(range(lo, hi + 1))
    runs = []
    for s in sessions:
        runs.append(asyncio.run(replay_session(a.history, s)))
        r = runs[-1]
        print(f"session {s}: {len(r['orders'])} orders, finale {r['fin']['sent']} sent, "
              f"late {r['fin']['late']}, blocks {r['blocks']}, {r['frames']} frames in {r['wall_s']:.1f}s", flush=True)
    desk = score_desk(a.history, sessions, runs)
    news = asyncio.run(replay_news(a.headlines))
    out = {"desk": desk, "news": news,
           "per_session": [{k: v for k, v in r.items() if k != "orders"} | {"n_orders": len(r["orders"])} for r in runs]}
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(out, indent=2, default=float))
    print(json.dumps({"desk": desk, "news": news}, indent=1))


if __name__ == "__main__":
    main()
