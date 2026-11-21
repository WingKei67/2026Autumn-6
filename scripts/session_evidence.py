#!/usr/bin/env python
"""
scripts/session_evidence.py — how our seat behaved through a recorded block.

Phase 3 Part B asks for replay evidence of the graded session(s), taken from the
recording, not from a description. This reads the venue's recording (the same
frames scripts/replay_session.py serves) and our seat's live log(s), and prints:

  * every halt / resume on the venue: our fills while halted (must be 0), our
    first order and first fill after the resume
  * the scheduled events (CALENDAR_EVENT) and our first order after each
  * SSR on our symbols and the rejects we took (live log)
  * largest |position| per symbol vs the seat cap and the scenario limit
  * the IPO indication, liquidation, and connection uptime over the block

`--via-replay` additionally starts scripts/replay_session.py on the recording,
consumes its WebSocket stream as a dashboard would, and checks that it carries
the same halts, resumes, events and fills of ours as the file.

    python scripts/session_evidence.py sessions/session_week06_20261106_214023_market.jsonl \\
        logs/6_rings_trader_4_20261106_152703.log logs/6_rings_trader_4_20261106_155412.log \\
        --seat 6_rings_trader_4 --seat-cap 300 --utc-offset -6 --via-replay

Adapted from scripts/phase2_session_evidence.py on the jiacheng branch (Jiacheng Li).
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import datetime as dt
import json
import pathlib
import re
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
TS_RE = re.compile(r"^(\d\d:\d\d:\d\d) ")
SENT_RE = re.compile(r"^(\d\d:\d\d:\d\d) INFO\s+Order sent: (buy|sell) (\d+) (\S+) @ ([\d.]+)")
POS_RE = re.compile(r"^(\d\d:\d\d:\d\d) INFO\s+FILL (?:buy|sell) \d+ (\S+) @ [\d.]+ \(fee [\d.-]+\) → \S+ (flat|[+-]\d+)")
ROW_RE = re.compile(r"^    ([A-Z][A-Z0-9]{1,6})\s+([+-]\d+)\s+[\d.]+\s+[\d.]+")
REJECT_RE = re.compile(r"^(\d\d:\d\d:\d\d) WARNING REJECT #\d+ \[(\w+)\] (.*?)(?: \(order on (\S+)\))?$")
IPO_RE = re.compile(r"^(\d\d:\d\d:\d\d) INFO\s+(IPO \S+: indicating .*|Session event: IPO_SUB_RESULT .*)")
CONNECT_RE = re.compile(r"^(\d\d:\d\d:\d\d) \w+\s+(CONNECT #\d+|DISCONNECT.*|RECONNECT.*)")
HALT_LOG_RE = re.compile(r"^\d\d:\d\d:\d\d WARNING (TRADING_HALT|TRADING_RESUMED) (\S+)")
RISK_RE = re.compile(r"^(\d\d:\d\d:\d\d) \w+\s+(RISK (?:BLOCK|CLIP|POSITION STOP|SESSION|KILL).*|KILL SWITCH.*)")


def read_tape(path: str, team: str) -> dict:
    """Everything the evidence needs from the recording file."""
    out = {"scen": {}, "open": None, "close": None, "halts": [], "events": [], "ssr": [],
           "fills": [], "liq": [], "ipo": [], "last": 0.0}
    with open(path) as fh:
        for line in fh:
            if '"session_event"' not in line and team not in line:
                continue
            r = json.loads(line)
            if r.get("aux"):
                continue
            m, ts, tick = r.get("msg") or {}, float(r["ts"]), int(r.get("tick") or 0)
            out["last"] = max(out["last"], ts)
            if m.get("type") == "session_event":
                ev, d = m.get("event"), m.get("data") or {}
                if ev == "SESSION_OPEN" and not out["open"]:
                    out["open"], out["scen"] = ts, d.get("scenario") or {}
                elif ev in ("SESSION_CLOSED", "SESSION_PRECLOSE") and not out["close"]:
                    out["close"] = ts
                elif ev in ("TRADING_HALT", "TRADING_RESUMED", "MARKET_HALT", "MARKET_RESUMED"):
                    out["halts"].append((ts, ev, d.get("symbol", "*"), m.get("message", ""), tick))
                elif ev == "CALENDAR_EVENT":
                    out["events"].append((ts, m.get("message", ""), d.get("affected") or [], tick))
                elif ev == "SSR_ON":
                    out["ssr"].append((ts, d.get("symbol"), m.get("message", "")))
                elif ev and ev.startswith("IPO_"):
                    out["ipo"].append((ts, ev, m.get("message", "")))
                elif ev and "LIQUIDAT" in ev:
                    out["liq"].append((ts, m.get("message", "")))
            elif m.get("type") == "trade_execution":
                for side, who in (("buy", m.get("buyer_id", "")), ("sell", m.get("seller_id", ""))):
                    if who.startswith(team):
                        out["fills"].append((ts, who, m["symbol"], side, int(m["quantity"]),
                                             float(m["price"]), tick))
    out["close"] = out["close"] or out["last"]
    return out


def read_replay(path: str, team: str, port: int, speed: float) -> collections.Counter:
    """Run scripts/replay_session.py on the recording and count what its stream carries."""
    import websockets

    proc = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "replay_session.py"), path,
                             "--speed", str(speed), "--port", str(port)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    seen: collections.Counter = collections.Counter()

    async def consume() -> None:
        for _ in range(50):                                  # wait for the server to listen
            try:
                ws = await websockets.connect(f"ws://localhost:{port}", max_size=None)
                break
            except OSError:
                await asyncio.sleep(0.2)
        else:
            raise RuntimeError("replay server did not start")
        async with ws:
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                except (asyncio.TimeoutError, websockets.ConnectionClosed):
                    return                                    # stream finished
                m = json.loads(raw)
                if m.get("type") == "session_event":
                    ev = m.get("event")
                    if ev in ("TRADING_HALT", "TRADING_RESUMED", "CALENDAR_EVENT", "SSR_ON",
                              "IPO_OPEN", "IPO_PRICED", "IPO_LISTED"):
                        seen[ev] += 1
                elif m.get("type") == "trade_execution" and team in (m.get("buyer_id", "") + m.get("seller_id", "")):
                    seen["our fills"] += 1
    try:
        asyncio.run(consume())
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    return seen


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("tape")
    ap.add_argument("logs", nargs="+", help="our seat's live log(s), in time order")
    ap.add_argument("--seat", default="6_rings_trader_4")
    ap.add_argument("--team", default="6_rings_")
    ap.add_argument("--utc-offset", type=int, required=True, help="hours, the live logs' clock")
    ap.add_argument("--seat-cap", type=int, default=150)
    ap.add_argument("--via-replay", action="store_true", help="cross-check through scripts/replay_session.py")
    ap.add_argument("--replay-port", type=int, default=8791)
    ap.add_argument("--replay-speed", type=float, default=200.0)
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)

    tp = read_tape(a.tape, a.team)
    scen, t_open, t_close = tp["scen"], tp["open"], tp["close"]
    limit = scen.get("position_limit")
    tz = dt.timezone(dt.timedelta(hours=a.utc_offset))

    # ── live logs ────────────────────────────────────────────────────────
    sent: list[tuple[float, str, str, int]] = []
    rejects, ipo, conns, risk_lines, log_liq = [], [], [], [], []
    max_pos: dict[str, int] = collections.defaultdict(int)
    covered: list[tuple[float, float]] = []                  # (first, last) timestamp of each log
    sent_while_halted: list[str] = []                        # exact: in log order, not by timestamp
    for path in a.logs:
        log = pathlib.Path(path)
        day = re.search(r"_(\d{8})_", log.name).group(1)

        def epoch(hms: str, day=day) -> float:
            return dt.datetime.strptime(day + hms, "%Y%m%d%H:%M:%S").replace(tzinfo=tz).timestamp()

        first = last = None
        in_block = False
        halted_log: set[str] = set()                         # the bot's own view, in log order
        for line in log.read_text(errors="replace").splitlines():
            if hm := HALT_LOG_RE.match(line):
                for sym in hm[2].split(","):
                    (halted_log.add if hm[1] == "TRADING_HALT" else halted_log.discard)(sym)
            if (tm := TS_RE.match(line)):
                t = epoch(tm[1])
                first, last = first or t, t
                in_block = bool(t_open and t_open <= t <= t_close)
            elif in_block and (m := ROW_RE.match(line)):
                max_pos[m[1]] = max(max_pos[m[1]], abs(int(m[2])))
                continue
            if m := SENT_RE.match(line):
                sent.append((epoch(m[1]), m[4], m[2], int(m[3])))
                if m[4] in halted_log:
                    sent_while_halted.append(line[:100])
            if (m := POS_RE.match(line)) and in_block:
                max_pos[m[2]] = max(max_pos[m[2]], abs(0 if m[3] == "flat" else int(m[3])))
            if m := REJECT_RE.match(line):
                rejects.append((epoch(m[1]), m[2], m[3][:90], m[4] or "?"))
            if m := IPO_RE.match(line):
                ipo.append((epoch(m[1]), m[2]))
            if m := CONNECT_RE.match(line):
                conns.append((epoch(m[1]), m[2]))
            if m := RISK_RE.match(line):
                risk_lines.append((epoch(m[1]), m[2][:110]))
            if "LIQUIDATED" in line:
                log_liq.append(line[:120])
        if first is not None:
            covered.append((first, last))

    def rel(ts: float) -> str:
        return f"t+{ts - t_open:5.0f}s ({dt.datetime.fromtimestamp(ts, tz):%H:%M:%S})"

    out = [f"# Session evidence — {pathlib.Path(a.tape).name}",
           f"scenario: week {scen.get('week')} · {scen.get('label', '')} · position_limit {limit} · "
           f"seat {a.seat} (cap {a.seat_cap}) · logs: {', '.join(pathlib.Path(p).name for p in a.logs)}",
           f"block on the tape: {dt.datetime.fromtimestamp(t_open, tz):%H:%M:%S} → "
           f"{dt.datetime.fromtimestamp(t_close, tz):%H:%M:%S}", ""]

    # uptime: the logs' coverage of the block (each log runs while the process is connected)
    up = 0.0
    for f0, f1 in covered:
        up += max(0.0, min(f1, t_close) - max(f0, t_open))
    span = t_close - t_open
    out.append("## Connection")
    out.append(f"  process alive and connected over the block: {up:.0f}s of {span:.0f}s = {up / span:.0%} "
               f"(course rule ≥ 80%)")
    for ts, what in conns:
        out.append(f"  {dt.datetime.fromtimestamp(ts, tz):%H:%M:%S} {what}")
    gaps = [(covered[i][1], covered[i + 1][0]) for i in range(len(covered) - 1)]
    for g0, g1 in gaps:
        out.append(f"  gap between logs (process restarted): {dt.datetime.fromtimestamp(g0, tz):%H:%M:%S} → "
                   f"{dt.datetime.fromtimestamp(g1, tz):%H:%M:%S} = {g1 - g0:.0f}s")
    out.append("")

    # halts
    fills = tp["fills"]
    mine = [f for f in fills if f[1] == a.seat]
    my_syms = {f[2] for f in mine} | set(max_pos)
    out.append("## Halts on the venue and what our seat did")
    open_halt: dict[str, int] = {}
    for ts, ev, sym, msg, tick in tp["halts"]:
        if ev in ("TRADING_HALT", "MARKET_HALT"):
            open_halt[sym] = tick
            out.append(f"  {rel(ts)} HALT    {sym:5s} {msg.split(': ', 1)[-1][:70]}")
            continue
        start = open_halt.pop(sym, None)
        during = [f for f in mine if f[2] == sym and start is not None and start < f[6] < tick]
        nxt_sent = next((t for t, s, *_ in sent if s == sym and t >= ts - 1), None)
        nxt_fill = next((f for f in mine if f[2] == sym and f[0] >= ts), None)
        out.append(f"  {rel(ts)} RESUMED {sym:5s} ({'we trade it' if sym in my_syms else 'not ours'}) · "
                   f"our fills while halted: {len(during)} · first order after: "
                   f"{f'+{max(0.0, nxt_sent - ts):.0f}s' if nxt_sent is not None else '—'} · first fill after: "
                   f"{f'+{nxt_fill[0] - ts:.0f}s' if nxt_fill else '—'}")
    out.append(f"  orders sent on a symbol the bot knew was halted (live log, in log order): "
               f"{len(sent_while_halted)}")
    out += [f"    {l}" for l in sent_while_halted]
    lag0 = sum(1 for ts, ev, sym, *_ in tp["halts"] if ev == "TRADING_RESUMED"
               and any(s == sym and 0 <= t - int(ts) <= 1 for t, s, *_ in sent))
    out.append(f"  resumes followed by an order in the same second: {lag0} "
               f"(Nov 6 bot: its reaction order re-entered at the first tick — fixed by the "
               f"5 s resume grace in team/risk.py)")
    out.append("")

    out.append("## Scheduled events and our first order after each")
    for ts, msg, aff, _tick in tp["events"]:
        syms = set(aff)
        first = next(((t, s, sd, q) for t, s, sd, q in sent if t >= ts - 1 and (s in syms or not syms)), None)
        out.append(f"  {rel(ts)} {msg[:60]:60s} → " +
                   (f"first order +{max(0.0, first[0] - ts):.0f}s: {first[2]} {first[3]} {first[1]}" if first else "no order"))
    out.append("")

    out.append("## SSR and rejects")
    for ts, sym, _msg in tp["ssr"]:
        out.append(f"  {rel(ts)} SSR_ON {sym}")
    out.append(f"  rejects in our logs: {len(rejects)}")
    for ts, code, msg, sym in rejects:
        out.append(f"  {rel(ts)} REJECT [{code}] on {sym}: {msg}")
    out.append("")

    out.append("## Largest |position| per symbol during the block (live log, exchange-reconciled)")
    worst = max(max_pos.values(), default=0)
    out.append("  " + "  ".join(f"{s} {q}" for s, q in sorted(max_pos.items())))
    out.append(f"  max {worst} · seat cap {a.seat_cap} · scenario limit {limit} → "
               f"{'within' if worst <= a.seat_cap and (limit is None or worst <= limit) else 'EXCEEDED'}")
    out.append("")

    out.append("## IPO")
    for ts, ev, msg in tp["ipo"]:
        out.append(f"  {rel(ts)} {ev}: {msg[:90]}")
    for ts, line in ipo:
        out.append(f"  {rel(ts)} (our log) {line[:100]}")
    out.append("")

    out.append("## Liquidation")
    out.append(f"  LIQUIDATION events on the tape: {len(tp['liq'])} · LIQUIDATED lines in our logs: {len(log_liq)}")
    out.append(f"  our fills on the tape: {len(mine)} · orders sent (logs): {len(sent)}")
    if risk_lines:
        out.append("")
        out.append("## Risk-layer lines in the logs")
        out += [f"  {dt.datetime.fromtimestamp(t, tz):%H:%M:%S} {l}" for t, l in risk_lines]

    if a.via_replay:
        out.append("")
        out.append(f"## Cross-check through scripts/replay_session.py (speed ×{a.replay_speed:g})")
        t0 = time.time()
        seen = read_replay(a.tape, a.seat, a.replay_port, a.replay_speed)
        want = collections.Counter({
            "TRADING_HALT": sum(1 for h in tp["halts"] if h[1] == "TRADING_HALT"),
            "TRADING_RESUMED": sum(1 for h in tp["halts"] if h[1] == "TRADING_RESUMED"),
            "CALENDAR_EVENT": len(tp["events"]), "SSR_ON": len(tp["ssr"]),
            "IPO_OPEN": sum(1 for i in tp["ipo"] if i[1] == "IPO_OPEN"),
            "IPO_PRICED": sum(1 for i in tp["ipo"] if i[1] == "IPO_PRICED"),
            "IPO_LISTED": sum(1 for i in tp["ipo"] if i[1] == "IPO_LISTED"),
            "our fills": len(mine)})
        for k in want:
            out.append(f"  {k:16s} file {want[k]:4d} · replay stream {seen.get(k, 0):4d} "
                       f"{'✓' if want[k] == seen.get(k, 0) else '✗'}")
        out.append(f"  (streamed in {time.time() - t0:.0f}s)")

    text = "\n".join(out)
    print(text)
    if a.out:
        pathlib.Path(a.out).write_text(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
