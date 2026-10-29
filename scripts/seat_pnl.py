"""What our seats actually did in a graded block, from the venue's own tape.

    python3 scripts/seat_pnl.py sessions/session_week04_*_market.jsonl

Why cash flow and not P&L: the venue grants every account its opening shares
at SESSION_OPEN, and a market-data export carries no portfolio snapshot, so
the cost basis of that inventory is unknowable from the tape. Deriving a cost
basis anyway (treating an unseen holding as zero) turns every sale of granted
stock into a fake short at a fake zero cost, which reads as a catastrophic
loss. Cash flow needs no basis:

    cash flow = sell proceeds - buy costs - fees paid as the aggressor

Where a seat ends a symbol net-flat, cash flow IS its trading P&L for that
symbol, with no assumption at all. Where it does not, the net share change is
valued at the last print and reported separately so the assumption is visible.

The number this prints is TRADING P&L. It is not the account's net worth,
which also moves with the granted inventory — the distinction that matters
when every scheduled event in a block happens to be a down move.
"""

from __future__ import annotations

import argparse
import collections
import json
import pathlib

TEAM_PREFIX = "6_rings"


def analyse(path: pathlib.Path, prefix: str = TEAM_PREFIX) -> None:
    last: dict[str, float] = {}
    cash: dict[str, float] = collections.defaultdict(float)
    fees: dict[str, float] = collections.defaultdict(float)
    delta: dict[str, dict[str, int]] = collections.defaultdict(
        lambda: collections.defaultdict(int))
    fills: collections.Counter = collections.Counter()
    events: list[tuple[str, str]] = []

    for line in path.open():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg = rec.get("msg") or {}
        kind = msg.get("type")
        if kind == "session_event" and msg.get("event", "").startswith("CALENDAR_EVENT"):
            events.append((msg["event"], msg.get("message", "")))
        if kind != "trade_execution":
            continue
        last[msg["symbol"]] = msg["price"]
        for seat, side in ((msg.get("buyer_id"), "buy"), (msg.get("seller_id"), "sell")):
            if not str(seat or "").startswith(prefix):
                continue
            qty, px, sym = msg["quantity"], msg["price"], msg["symbol"]
            fills[seat] += 1
            cash[seat] += px * qty if side == "sell" else -px * qty
            delta[seat][sym] += qty if side == "buy" else -qty
            if msg.get("aggressor") == side:
                fees[seat] += msg.get("fee", 0.0)

    print(f"\n{path.name}")
    for _, message in events:
        print(f"  event: {message}")
    if not fills:
        print(f"  no fills by any '{prefix}' seat in this tape")
        return

    print(f"\n  {'seat':24s} {'fills':>5} {'cash flow':>12} {'fees':>8} "
          f"{'open @last':>12} {'trading P&L':>12}")
    total = 0.0
    for seat in sorted(fills):
        open_value = sum(q * last.get(s, 0.0) for s, q in delta[seat].items() if q)
        pnl = cash[seat] - fees[seat] + open_value
        total += pnl
        flat = not any(delta[seat].values())
        print(f"  {seat:24s} {fills[seat]:>5} {cash[seat]:>+12.2f} {fees[seat]:>8.2f} "
              f"{open_value:>+12.2f} {pnl:>+12.2f}" + ("   (ended flat)" if flat else ""))
        left = {s: q for s, q in delta[seat].items() if q}
        if left:
            print(f"  {'':24s}   net share change still open: {left}")
    print(f"  {'':24s} {'':>5} {'':>12} {'':>8} {'TEAM':>12} {total:>+12.2f}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tapes", nargs="+", type=pathlib.Path)
    ap.add_argument("--team", default=TEAM_PREFIX, help="seat id prefix")
    args = ap.parse_args()
    for tape in args.tapes:
        analyse(tape, args.team)


if __name__ == "__main__":
    main()
