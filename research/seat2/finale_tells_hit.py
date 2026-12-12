"""Seat 2's tell hit rate in the finale: our orders from the run log, labels from the market recording.

    PYTHONPATH=engine:. python -m research.seat2.finale_tells_hit \\
        logs/finale/run_1206_1052.log season/session_week10_20261206_171016_market.jsonl

The label is the one trader_3's evidence uses (scripts/session_evidence.py,
desk_tells): replay the TellTracker over the desk's prints in the recording.
A tell is "worked" when the desk's own 9+ share order follows within 6 ticks,
and its label is that order's side. A scored moment is a worked tell where our
net order side on that symbol, within TELL_WINDOW_S after it, is not zero.

Seat 2 has no frame tapes, so our orders come from the log's ACK lines. Those
are stamped in whole seconds by the laptop's clock. We line the two clocks up
with our own fills: each FILL in the log is also a trade_execution in the
recording, with the server's exact timestamp. A filled order takes the
server's time; an order that did not fill takes its log second + the median
sub-second lag seen on the filled ones.
"""

from __future__ import annotations

import json
import re
import statistics
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from itertools import pairwise
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT), str(ROOT / "engine")]

from session_evidence import TELL_WINDOW_S, _ct, _z, desk_tells

SEAT = "6_rings_trader_2"
CT = timezone(timedelta(hours=-6))       # Dec 2026 is CST
LINE = re.compile(r"^(\d\d):(\d\d):(\d\d)\s+[A-Z]+\s+(ACK|FILL) (.*)$")
ACK = re.compile(r"^\S+ (buy|sell) (\d+) (\S+) @ ([\d.]+)")
FILL = re.compile(r"^\S+ (buy|sell) (\d+) (\S+) @ ([\d.]+)")


def log_orders(log: Path, day: datetime) -> tuple[list[tuple[float, str, int, float]], list[tuple[float, str, int, float]]]:
    """(acks, fills) from the run log as (epoch seconds of the log's whole second, symbol, ±qty, price)."""
    acks, fills = [], []
    for raw in log.read_text().splitlines():
        m = LINE.match(raw)
        if not m:
            continue
        t = day.replace(hour=int(m[1]), minute=int(m[2]), second=int(m[3])).timestamp()
        k = (ACK if m[4] == "ACK" else FILL).match(m[5])
        if k:
            row = (t, k[3], int(k[2]) * (1 if k[1] == "buy" else -1), float(k[4]))
            (acks if m[4] == "ACK" else fills).append(row)
    return acks, fills


def our_trades(market: Path) -> list[tuple[float, str, int, float]]:
    """Our trade_executions in the recording: (server ts, symbol, ±qty, price)."""
    out = []
    with open(market) as fh:
        for line in fh:
            if SEAT not in line:
                continue
            rec = json.loads(line)
            m = rec["msg"]
            if m.get("type") == "trade_execution":
                side = 1 if m["buyer_id"] == SEAT else -1
                out.append((float(rec["ts"]), m["symbol"], side * int(m["quantity"]), float(m["price"])))
    return out


def block(market: Path) -> tuple[float, float]:
    """The Week 10 block: the SESSION_OPEN of week 10 to the next SESSION_CLOSED."""
    t0 = t1 = None
    with open(market) as fh:
        for line in fh:
            if '"session_event"' not in line:
                continue
            rec = json.loads(line)
            ev = rec["msg"].get("event")
            if ev == "SESSION_OPEN" and t0 is None and (rec["msg"].get("data") or {}).get("week") == 10:
                t0 = float(rec["ts"])
            elif ev == "SESSION_CLOSED" and t0 is not None and t1 is None:
                t1 = float(rec["ts"])
    if t0 is None or t1 is None:
        raise SystemExit("no complete week-10 block in the recording")
    return t0, t1


def timed_orders(acks, log_fills, server_fills) -> tuple[list[tuple[float, str, int]], float, int]:
    """Each ACK with a server-clock time. Returns (orders, median lag, how many matched a fill).

    A log FILL is matched to a recording trade with the same symbol, signed qty and
    price whose server time falls within 3 s of the log second; the log second of
    the ACK just before it gets the trade's server time."""
    pool = list(server_fills)
    lag_by_ack: dict[int, float] = {}
    lags = []
    for ft, sym, q, px in log_fills:
        j = next((i for i, (st, s, sq, sp) in enumerate(pool)
                  if s == sym and sq == q and abs(sp - px) < 1e-6 and -1.0 <= st - ft <= 3.0), None)
        if j is None:
            continue
        st = pool.pop(j)[0]
        a = next((i for i in range(len(acks) - 1, -1, -1)
                  if i not in lag_by_ack and acks[i][1] == sym and acks[i][2] == q and acks[i][0] <= ft + 0.5), None)
        if a is not None:
            lag_by_ack[a] = st
            lags.append(st - acks[a][0])
    lag = statistics.median(lags) if lags else 0.5
    orders = [(lag_by_ack.get(i, t + lag), sym, q) for i, (t, sym, q, _px) in enumerate(acks)]
    return sorted(orders), lag, len(lag_by_ack)


def net_side(orders, sym: str, a: float, b: float) -> int:
    net = sum(q for t, s, q in orders if s == sym and a <= t <= b)
    return (net > 0) - (net < 0)


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    log, market = Path(argv[1]), Path(argv[2])
    t0, t1 = block(market)
    day = datetime.fromtimestamp(t0, CT).replace(hour=0, minute=0, second=0, microsecond=0)
    acks, log_fills = log_orders(log, day)
    acks = [a for a in acks if t0 - 5 <= a[0] <= t1 + 5]
    log_fills = [f for f in log_fills if t0 - 5 <= f[0] <= t1 + 5]
    server = [f for f in our_trades(market) if t0 <= f[0] <= t1]
    orders, lag, matched = timed_orders(acks, log_fills, server)

    print(f"=== S9 · {SEAT} · tells scored against the market recording {market.name}")
    print(f"block {_ct(t0)}-{_ct(t1)} CT · orders (ACK lines) {len(acks)} · fills: log {len(log_fills)},"
          f" recording {len(server)} · ACKs given the server time of their fill: {matched} ·"
          f" median server-minus-log-second {lag:.3f} s (used for the rest)")

    tells = [x for x in desk_tells(market, t0, t1) if t0 <= x[1] <= t1]
    lab = [x for x in tells if x[3]]
    print(f"desk tells in the block: {len(tells)} · worked (desk's own 9+ order within 6 ticks): {len(lab)}")
    for win in (TELL_WINDOW_S, 3.0, 5.0):
        scored = [(ts, x, s, w) for x, ts, _e, w in lab if (s := net_side(orders, x.symbol, ts, ts + win))]
        hit = sum(s == w for *_, s, w in scored)
        tag = "  <- the window trader_3's evidence uses" if win == TELL_WINDOW_S else ""
        print(f"  our net side within {win:.0f}s of a worked tell: {len(scored)} scored moments, {hit} with the"
              f" desk = {100 * hit / max(1, len(scored)):.1f}% (z {_z(hit, len(scored)):.1f}){tag}")
    scored = [(ts, x, s, w) for x, ts, _e, w in lab if (s := net_side(orders, x.symbol, ts, ts + TELL_WINDOW_S))]
    print("  bar: >= 50 moments at >= 65% (partial: >= 57% and significant, or 10-49 moments at >= 80%)")
    edges = [t0 + 1800 * k for k in range(int((t1 - t0) // 1800) + 1)] + [t1]
    for a, b in pairwise(edges):
        seg = [z for z in scored if a <= z[0] < b]
        print(f"    {_ct(a)}-{_ct(b)}: {sum(s == w for *_, s, w in seg)}/{len(seg)}")
    by_q = Counter((x.qty, s == w) for _, x, s, w in scored)
    print("    by tell size: " + "  ".join(
        f"q{q}:{by_q[(q, True)]}/{by_q[(q, True)] + by_q[(q, False)]}" for q in range(1, 9)))
    view = [x for x in lab if x[0].direction]
    print(f"  the rule itself on every worked tell (no orders involved): {sum(x[0].direction == x[3] for x in view)}"
          f"/{len(view)} = {100 * sum(x[0].direction == x[3] for x in view) / max(1, len(view)):.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
