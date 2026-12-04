#!/usr/bin/env python
"""Profile the bot's decision path on a recorded session.

Replays a course market recording (session_week0N_*_market.jsonl[.gz]: book
snapshots, trades and session events of the primary venue) through a trader
module's real objects, offline, and times the two hot paths separately:

  ingest   one book_snapshot frame: parse (WIRE.validate_json) -> MarketData
           .update_book -> the primary hook (risk.on_quote + lead-lag detector)
  decide   one on_tick(market, portfolio) call, run every TICK_INTERVAL of
           recorded time (the SDK's trading_loop cadence)

Session events (FLASH, CALENDAR_EVENT, halts, IPO) go through the bot's own
`_on_session_event`, so plans, flashes and halts are exercised exactly as live.
Orders the strategy emits go to a fake socket (nothing leaves the machine).

Method: time.perf_counter_ns() around each call, single process, GC left on,
no other work in the loop; every configuration is replayed --repeat times and
the run with the median total is reported (the first run warms caches).

    PYTHONPATH=engine:. python scripts/profile_hot_path.py <recording> --bot team.trader_w9
    PYTHONPATH=engine:. python scripts/profile_hot_path.py <recording> --bot team.trader_w9 \
        --bot team.trader_w10 --repeat 5 --markdown
    PYTHONPATH=engine:. python scripts/profile_hot_path.py <recording> --bot team.trader_w9 --cprofile
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import cProfile
import gzip
import importlib
import io
import json
import logging
import os
import pstats
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

# the trader modules read these at import
os.environ.setdefault("TICK_INTERVAL", "0.1")
os.environ.setdefault("TEAM_ID", "profile_seat")
os.environ.setdefault("RISK_DIR", tempfile.mkdtemp(prefix="profile_risk_"))
os.environ.setdefault("STRUCTLOG", "0")          # w10: no decision log file while profiling

TICK_S = float(os.environ["TICK_INTERVAL"])


class _FakeWS:
    """Stands in for the exchange socket: counts what would have been sent."""

    def __init__(self) -> None:
        self.sent = 0

    async def send(self, raw: str) -> None:
        self.sent += 1


class ReplayClock:
    """Recorded time for the bot's monotonic clock: the token buckets, cooldowns,
    risk windows and link deadlines see the session's own pace, not the
    replay's (50 minutes go by in half a second)."""

    def __init__(self) -> None:
        self.t = 1e6

    def __call__(self) -> float:
        return self.t


class _TimeShim:
    """`time` for the trader modules: monotonic() is the replay clock,
    everything else (perf_counter for the latency stats) the real thing."""

    def __init__(self, clock: ReplayClock) -> None:
        self.monotonic = clock

    def __getattr__(self, name: str):
        return getattr(time, name)


BOT_MODULES = ("team.trader_w7", "team.trader_w8", "team.trader_w9", "team.trader_w10", "team.risk")


def install_clock(clock: ReplayClock) -> Callable[[], None]:
    """Point the trader modules' `time` at the replay clock; returns the undo."""
    saved = {}
    for name in BOT_MODULES:
        mod = sys.modules.get(name)
        if mod is not None and hasattr(mod, "time"):
            saved[name] = mod.time
            mod.time = _TimeShim(clock)

    def restore() -> None:
        for name, t in saved.items():
            sys.modules[name].time = t
    return restore


@dataclass
class Frame:
    ts: float
    kind: str        # "book" | "trade" | "event"
    raw: str         # the wire JSON, exactly as the socket would deliver it


@dataclass
class Result:
    bot: str
    ingest_ns: list[int] = field(default_factory=list)
    decide_ns: list[int] = field(default_factory=list)
    signals: int = 0
    sent: int = 0
    trail: list[tuple] = field(default_factory=list)   # (tick, symbol, side, qty, price) per signal

    @property
    def total_ms(self) -> float:
        return (sum(self.ingest_ns) + sum(self.decide_ns)) / 1e6


def load(path: Path, limit: int | None = None) -> list[Frame]:
    """Recording -> frames in arrival order (book, trade, session_event only)."""
    opener = gzip.open if path.suffix == ".gz" else open
    kinds = {"book_snapshot": "book", "trade_execution": "trade", "session_event": "event"}
    out: list[Frame] = []
    with opener(path, "rt") as fh:
        for line in fh:
            rec = json.loads(line)
            if rec.get("aux"):
                continue
            msg = rec.get("msg") or {}
            kind = kinds.get(msg.get("type"))
            if kind is None:
                continue
            out.append(Frame(float(rec["ts"]), kind, json.dumps(msg)))
            if limit and len(out) >= limit:
                break
    return out


SYNTH_SYMBOLS = ("AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOGL", "META", "NFLX", "AMD", "INTC",
                 "ARENA10", "ORCA")


def synthetic_frames(seconds: int = 600, seed: int = 7, symbols=SYNTH_SYMBOLS) -> list[Frame]:
    """A deterministic stand-in for a recording (CI has none): one book per
    symbol a second on a random walk, with what the strategy reacts to — two
    FLASHes, a single-name and a market-wide CALENDAR_EVENT, a halt and its
    resume, and an occasional one-sided book."""
    import random
    rng = random.Random(seed)
    px = {s: 50.0 + 40.0 * i for i, s in enumerate(symbols)}
    events = {
        60: ("FLASH", {"symbol": symbols[2], "pct": 0.021, "revert_ticks": 2}),
        150: ("CALENDAR_EVENT", {"symbol": symbols[0], "affected": [symbols[0]], "pct": -0.03,
                                 "ramp_ticks": 15, "overshoot": 1.4, "kind": "earnings"}),
        240: ("TRADING_HALT", {"symbol": symbols[5], "duration": 20}),
        262: ("TRADING_RESUMED", {"symbol": symbols[5]}),
        330: ("FLASH", {"symbol": symbols[7], "pct": -0.018, "revert_ticks": 2}),
        420: ("CALENDAR_EVENT", {"market_wide": True, "affected": list(symbols[:6]), "pct": 0.02,
                                 "ramp_ticks": 15, "overshoot": 1.3, "kind": "econ_print"}),
    }
    out: list[Frame] = []
    t0 = 1_800_000_000.0
    for sec in range(seconds):
        if sec in events:
            ev, data = events[sec]
            out.append(Frame(t0 + sec, "event", json.dumps(
                {"type": "session_event", "event": ev, "message": f"synthetic {ev}", "data": data})))
        for k, sym in enumerate(symbols):
            px[sym] *= 1.0 + rng.gauss(0.0, 0.0008)
            mid = px[sym]
            half = mid * rng.uniform(0.0003, 0.002)
            bids = [[round(mid - half - 0.01 * j, 2), 10.0] for j in range(5)]
            asks = [[round(mid + half + 0.01 * j, 2), 10.0] for j in range(5)]
            if rng.random() < 0.01:
                bids = []                                   # a one-sided book now and then
            out.append(Frame(t0 + sec + k / (len(symbols) + 1), "book", json.dumps(
                {"type": "book_snapshot", "symbol": sym, "bids": bids, "asks": asks,
                 "mid_price": round(mid, 4), "spread": round(2 * half, 4),
                 "ref_price": round(mid * (1 + rng.gauss(0, 0.0002)), 4)})))
    return out


def build(module_name: str):
    """(bot, owner, WIRE) for a trader module, wired as tests/test_risk_w9.py does."""
    mod = importlib.import_module(module_name)
    trader_cls = next(getattr(mod, n) for n in ("Week10Trader", "Week9Trader") if hasattr(mod, n))
    bot_cls = next(getattr(mod, n) for n in ("W10Bot", "W9Bot") if hasattr(mod, n))
    wire = importlib.import_module("team.trader_w7").WIRE
    owner = trader_cls()
    bot = bot_cls(owner, [])
    bot._ws = _FakeWS()
    bot._session_open = True
    bot.auction = False
    bot.portfolio.cash = 300_000.0
    owner.books_ready = True
    bot._open_t = time.monotonic() - 1000          # links past their warm-up
    bot.risk.on_connect("primary")
    return bot, owner, wire


def fee_frame(ts: float, taker: float) -> Frame:
    """The FEE_SCHEDULE the live seat received at connect (the market recording
    does not carry it): S7's primary charged 200 bp taker, S8's 400 bp."""
    msg = {"type": "session_event", "event": "FEE_SCHEDULE",
           "message": f"Venue fee schedule: taker {1e4 * taker:.1f} bps",
           "data": {"port": 8765, "taker": taker, "rebate": -taker / 4}}
    return Frame(ts, "event", json.dumps(msg))


async def replay(module_name: str, frames: list[Frame]) -> Result:

    clock = ReplayClock()
    bot, owner, wire = build(module_name)
    restore = install_clock(clock)
    try:
        return await _replay(bot, owner, wire, clock, module_name, frames)
    finally:
        restore()


async def _replay(bot, owner, wire, clock, module_name: str, frames: list[Frame]) -> Result:
    from shared.messages import BookSnapshot, SessionEvent, TradeExecution

    bot.risk.clock = clock
    bot._tok_t = clock.t
    bot._open_t = clock.t - 1000
    res = Result(module_name)
    perf = time.perf_counter_ns
    seeded = False
    t0_rec = frames[0].ts if frames else 0.0
    next_tick = t0_rec + TICK_S
    for fr in frames:
        # the SDK loop: on_tick every TICK_S of (recorded) time, between frames
        while fr.ts >= next_tick:
            clock.t = 1e6 + (next_tick - t0_rec)
            next_tick += TICK_S
            if not seeded:
                continue
            t0 = perf()
            sig = owner.on_tick(bot.market, bot.portfolio)
            res.decide_ns.append(perf() - t0)
            if sig is not None:
                res.signals += 1
                res.trail.append((len(res.decide_ns), sig.symbol, sig.side, int(sig.quantity), sig.price))
                # exactly the SDK trading_loop's path: its gate, then _place_order
                approved, _ = bot.risk.check_order(sig.symbol, sig.side, sig.quantity, sig.price,
                                                   bot.portfolio, bot.market)
                if approved:
                    await bot._place_order(sig)        # risk check + the fake send (not timed)
        clock.t = 1e6 + (fr.ts - t0_rec)
        if fr.kind == "book":
            t0 = perf()
            msg = wire.validate_json(fr.raw)
            bot.market.update_book(msg)
            res.ingest_ns.append(perf() - t0)
            if not seeded and isinstance(msg, BookSnapshot) and len(bot.market._books) >= 10:
                # starting grant: 20 shares a symbol, as the hosted sessions give
                bot.portfolio.positions = {s: 20 for s in bot.market._books}
                seeded = True
        elif fr.kind == "trade":
            msg = wire.validate_json(fr.raw)
            if isinstance(msg, TradeExecution):
                bot.market.update_trade(msg)
                bot._on_trade(msg)
        else:
            msg = wire.validate_json(fr.raw)
            if isinstance(msg, SessionEvent) and msg.event not in ("SESSION_CLOSED",):
                await bot._on_session_event(msg)
                bot._session_open, bot.auction = True, False
    res.sent = bot._ws.sent
    return res


def pct(xs: list[int], q: float) -> float:
    s = sorted(xs)
    return s[min(int(q * len(s)), len(s) - 1)] / 1e3 if s else float("nan")


def row(name: str, xs: list[int]) -> dict:
    return {"path": name, "n": len(xs), "mean_us": statistics.fmean(xs) / 1e3 if xs else float("nan"),
            "p50_us": pct(xs, .50), "p95_us": pct(xs, .95), "p99_us": pct(xs, .99),
            "max_us": max(xs) / 1e3 if xs else float("nan")}


def run(module_name: str, frames: list[Frame], repeat: int) -> Result:
    with open(os.devnull, "w") as null, contextlib.redirect_stdout(null):
        results = [asyncio.run(replay(module_name, frames)) for _ in range(repeat)]
    results.sort(key=lambda r: r.total_ms)
    return results[len(results) // 2]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("recording", type=Path, nargs="?",
                    help="session_*.jsonl[.gz]; omit with --synthetic")
    ap.add_argument("--synthetic", type=int, default=None, metavar="SECONDS",
                    help="replay a generated session of this length instead (CI)")
    ap.add_argument("--bot", action="append", default=[], help="trader module (repeatable)")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--limit", type=int, default=None, help="first N frames only")
    ap.add_argument("--taker", type=float, default=None,
                    help="primary taker fee to announce first (live: S7 0.02, S8 0.04)")
    ap.add_argument("--cprofile", action="store_true", help="cProfile the first --bot instead")
    ap.add_argument("--markdown", action="store_true", help="print a markdown table")
    ap.add_argument("--json", type=Path, default=None, help="also write the rows here")
    args = ap.parse_args()
    bots = args.bot or ["team.trader_w9"]
    logging.disable(logging.CRITICAL)                 # log I/O is not the decision path

    if args.synthetic:
        frames = synthetic_frames(args.synthetic)
        args.recording = Path(f"synthetic_{args.synthetic}s")
    elif args.recording is None:
        ap.error("a recording, or --synthetic SECONDS")
    else:
        frames = load(args.recording, args.limit)
    if args.taker is not None and frames:
        frames.insert(0, fee_frame(frames[0].ts, args.taker))
    n_book = sum(f.kind == "book" for f in frames)
    span = frames[-1].ts - frames[0].ts if frames else 0.0
    print(f"# {args.recording.name}: {len(frames):,} frames ({n_book:,} book snapshots) "
          f"over {span / 60:.1f} min; tick {TICK_S}s; primary taker "
          f"{'bot default' if args.taker is None else f'{1e4 * args.taker:.0f} bp'}; python {sys.version.split()[0]}")

    if args.cprofile:
        prof = cProfile.Profile()
        prof.enable()
        asyncio.run(replay(bots[0], frames))
        prof.disable()
        buf = io.StringIO()
        pstats.Stats(prof, stream=buf).sort_stats("tottime").print_stats(25)
        print(buf.getvalue())
        return 0

    rows, trails = [], {}
    for b in bots:
        r = run(b, frames, args.repeat)
        trails[b] = r.trail
        for name, xs in (("ingest (per book frame)", r.ingest_ns), ("decide (per on_tick)", r.decide_ns)):
            rows.append({"bot": b, **row(name, xs)})
        rows.append({"bot": b, "path": "total replay", "n": r.signals, "mean_us": float("nan"),
                     "p50_us": float("nan"), "p95_us": float("nan"), "p99_us": float("nan"),
                     "max_us": float("nan"), "total_ms": r.total_ms, "signals": r.signals})
    if args.markdown:
        print("| bot | path | n | mean µs | p50 µs | p95 µs | p99 µs | max µs |")
        print("|---|---|---:|---:|---:|---:|---:|---:|")
        for x in rows:
            if x["path"] == "total replay":
                print(f"| {x['bot']} | **total on the path** | {x['signals']} signals | "
                      f"{x['total_ms']:.0f} ms | | | | |")
                continue
            print(f"| {x['bot']} | {x['path']} | {x['n']:,} | {x['mean_us']:.1f} | {x['p50_us']:.1f} | "
                  f"{x['p95_us']:.1f} | {x['p99_us']:.1f} | {x['max_us']:.0f} |")
    else:
        for x in rows:
            print(json.dumps(x, default=float))
    if len(trails) > 1:
        ref = trails[bots[0]]
        for b in bots[1:]:
            same = trails[b] == ref
            print(f"decisions {bots[0]} vs {b}: {'IDENTICAL' if same else 'DIFFERENT'} "
                  f"({len(ref)} vs {len(trails[b])} signals)")
            if not same:
                for x, y in zip(ref, trails[b]):
                    if x != y:
                        print("  first difference:", x, "vs", y)
                        break
    if args.json:
        args.json.write_text(json.dumps(rows, indent=1, default=float))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
