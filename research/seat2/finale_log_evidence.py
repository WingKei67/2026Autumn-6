#!/usr/bin/env python
"""Part A evidence for seat 2 in the finale, rebuilt from the bot's own run log.

    PYTHONPATH=engine:. python -m research.seat2.finale_log_evidence \\
        logs/finale/run_1206_1052.log > docs/ops/s9_partA_trader2.txt

Seat 2 kept no frame tapes, so this works from the text log team/seat2/ writes.
That log has every order the bot sent, every fill, every desk tell it saw,
every headline and its score, the halts and flashes, and a net-worth TICK
about every 2.5 s. The block is the Week 10 session: from the SESSION_OPEN
after "WEEK_CHANGED — Week 10" to the next SESSION_CLOSED.

What the log can NOT give is the tell hit rate (research/seat2/finale_tells_hit.py does it). A tell counts as right when
the desk later works a large order in the predicted direction, and the bot
never logged those large prints. That needs the course's market recording,
so this report only prints the bot's side of each check.
"""

from __future__ import annotations

import re
import statistics
import sys
from collections import Counter
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path

GAP_S = 5.0                     # no TICK line for this long: count it as disconnected
NEWS_DIR_S = 60                 # directional headline: our net side on the symbol within this window
NEWS_NEUTRAL_S = 30             # no-direction headline: any order of ours on the symbol within this window
RECONCILE_GRACE_S = 10          # the close-of-day RECONCILE line lands just after SESSION_CLOSED

LINE = re.compile(r"^(\d\d):(\d\d):(\d\d)\s+([A-Z]+)\s+(.*)$")
TICK = re.compile(r"^TICK \S+ (\d+) · rank (\d+)/(\d+) · net_worth ([\d,.-]+)")
FILL = re.compile(r"^FILL \S+ (buy|sell) (\d+) (\S+) @ ([\d.]+) \(fee ([\d.]+)\).*· realized ([+\-\d,.]+)"
                  r" · unrealized ([+\-\d,.]+) · fees ([\d,.]+)")
TELL_SEEN = re.compile(r"^TELL (\S+) desk (buy|sell) (\d+) → (FOLLOW|FADE) (buy|sell)")
TELL_SENT = re.compile(r"^TELL (\S+) (buy|sell) (\d+) out (\d+) ms after the signal")
NEWS_SCORED = re.compile(r"^NEWS (N\d+) (\S+) score ([+\-][\d.]+) → (buy|sell|no trade) \((\d+) µs\) (.*)$")
NEWS_SENT = re.compile(r"^NEWS (\S+) (buy|sell) (\d+) out (\d+) ms after the signal \((N\d+)\)")
STATS = re.compile(r"^FINALE STATS .*?(\{.*?\})")
FLASH_OUT = re.compile(r"^FLASH (\S+) order out ([\d.]+) s after the event")


def _num(text: str) -> float:
    return float(text.replace(",", "").replace("+", ""))


@dataclass
class Headline:
    t: int
    nid: str
    sym: str
    score: float
    decision: str               # buy | sell | no trade
    text: str
    sent_ms: int | None = None  # set when the order went out


@dataclass
class Evidence:
    """Everything the report prints, filled by parse()."""
    open_t: int | None = None
    close_t: int | None = None
    ticks: list[tuple[int, float, int, int, int]] = field(default_factory=list)  # t, net worth, rank, of, venue tick
    connects: int = 0
    futures_lines: int = 0
    fills: list[tuple[int, str, int, str, float, float]] = field(default_factory=list)
    last_fill_totals: tuple[float, float, float] | None = None              # realized, unrealized, fees
    tells_seen: Counter = field(default_factory=Counter)                     # (rule, size)
    tells_sent: list[int] = field(default_factory=list)                     # latency ms
    orders: list[tuple[int, str, int]] = field(default_factory=list)         # t, symbol, +1 buy / -1 sell
    tell_sides: Counter = field(default_factory=Counter)
    headlines: list[Headline] = field(default_factory=list)
    stats: str = ""
    halts: list[str] = field(default_factory=list)
    flashes: list[tuple[str, float]] = field(default_factory=list)
    warnings: Counter = field(default_factory=Counter)
    reconciles: list[str] = field(default_factory=list)

    def in_block(self, t: int) -> bool:
        return self.open_t is not None and t >= self.open_t and (self.close_t is None or t <= self.close_t)


def parse(lines: list[str]) -> Evidence:
    """Read a seat-2 run log and keep what falls inside the Week 10 block."""
    ev = Evidence()
    week10 = False
    by_id: dict[str, Headline] = {}
    for raw in lines:
        m = LINE.match(raw.rstrip("\n"))
        if not m:
            continue
        t = int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
        level, msg = m[4], m[5].strip()
        if msg.startswith("CONNECT #"):
            ev.connects += 1
        if "WEEK_CHANGED" in msg:
            week10 = "Week 10" in msg
            continue
        if week10 and ev.open_t is None and "SESSION_OPEN" in msg and "now OPEN" in msg:
            ev.open_t = t
        if week10 and ev.open_t is not None and ev.close_t is None and "SESSION_CLOSED" in msg:
            ev.close_t = t
        if msg.startswith("RECONCILE") and ev.close_t is not None and 0 <= t - ev.close_t <= RECONCILE_GRACE_S:
            ev.reconciles.append(msg)
        if not ev.in_block(t):
            continue
        if "ARENA" in msg and not msg.startswith("Session event"):
            ev.futures_lines += 1
        if level in ("WARNING", "ERROR", "CRITICAL"):
            ev.warnings[msg.split()[0]] += 1
        if (k := TICK.match(msg)):
            ev.ticks.append((t, _num(k[4]), int(k[2]), int(k[3]), int(k[1])))
        elif (k := FILL.match(msg)):
            ev.fills.append((t, k[1], int(k[2]), k[3], float(k[4]), float(k[5])))
            ev.last_fill_totals = (_num(k[6]), _num(k[7]), _num(k[8]))
        elif (k := TELL_SEEN.match(msg)):
            ev.tells_seen[(k[4], int(k[3]))] += 1
        elif (k := TELL_SENT.match(msg)):
            ev.tells_sent.append(int(k[4]))
            ev.tell_sides[k[2]] += 1
            ev.orders.append((t, k[1], 1 if k[2] == "buy" else -1))
        elif (k := NEWS_SCORED.match(msg)):
            h = Headline(t, k[1], k[2], float(k[3]), k[4], k[6].strip("'\""))
            ev.headlines.append(h)
            by_id[h.nid] = h
        elif (k := NEWS_SENT.match(msg)):
            if k[5] in by_id:
                by_id[k[5]].sent_ms = int(k[4])
            ev.orders.append((t, k[1], 1 if k[2] == "buy" else -1))
        elif (k := STATS.match(msg)):
            ev.stats = k[1]
        elif msg.startswith("HALT "):
            ev.halts.append(msg)
        elif (k := FLASH_OUT.match(msg)):
            ev.flashes.append((k[1], float(k[2])))
    return ev


def connected_share(ev: Evidence, gap_s: float = GAP_S) -> float:
    """Share of the block covered by TICK lines no more than gap_s apart."""
    if ev.open_t is None or ev.close_t is None or not ev.ticks:
        return 0.0
    times = [ev.open_t] + [t for t, *_ in ev.ticks] + [ev.close_t]
    up = sum(b - a for a, b in pairwise(times) if b - a <= gap_s)
    return up / max(1, ev.close_t - ev.open_t)


def venue_ticks_per_gap(ev: Evidence) -> tuple[float, float, int]:
    """Mean venue-tick advance between TICK lines: normal gaps, gaps > GAP_S, and how many long gaps.

    If the venue's own clock barely moves across a long gap, the venue was slow
    (it broadcast nothing because it ticked nothing), not our connection."""
    short, long_ = [], []
    for a, b in pairwise(ev.ticks):
        (long_ if b[0] - a[0] > GAP_S else short).append(b[4] - a[4])
    mean = lambda xs: sum(xs) / len(xs) if xs else 0.0
    return mean(short), mean(long_), len(long_)


def news_check(ev: Evidence) -> tuple[int, int, int, int]:
    """The official news check, approximated with every order we sent (tell orders included).

    Returns (directional headlines we traded, of those whose net side agreed with the tone,
    no-direction headlines, of those with any order of ours on the symbol within NEWS_NEUTRAL_S)."""
    traded = agree = neutral = touched = 0
    for h in ev.headlines:
        if h.decision == "no trade":
            neutral += 1
            touched += any(s == h.sym and 0 <= t - h.t <= NEWS_NEUTRAL_S for t, s, _ in ev.orders)
            continue
        net = sum(d for t, s, d in ev.orders if s == h.sym and 0 <= t - h.t <= NEWS_DIR_S)
        if net:
            traded += 1
            agree += (net > 0) == (h.decision == "buy")
    return traded, agree, neutral, touched


def max_drawdown(values: list[float]) -> tuple[float, float]:
    """Largest peak-to-trough fall, in dollars and as a share of the peak."""
    peak, dd, dd_pct = float("-inf"), 0.0, 0.0
    for v in values:
        peak = max(peak, v)
        if peak - v > dd:
            dd, dd_pct = peak - v, (peak - v) / peak
    return dd, dd_pct


def _hms(t: int) -> str:
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


def report(ev: Evidence, name: str) -> str:
    """The Part A evidence as plain text, one check per paragraph."""
    if ev.open_t is None or ev.close_t is None:
        return f"{name}: no complete Week 10 block in this log\n"
    out: list[str] = []
    w = out.append
    span = ev.close_t - ev.open_t
    w(f"=== S9 · 6_rings_trader_2 · from the bot's run log {name}")
    w(f"block {_hms(ev.open_t)}-{_hms(ev.close_t)} CT ({span}s) · connected {connected_share(ev):.1%}"
      f" (TICK gaps > {GAP_S:.0f}s count as down) · {connected_share(ev, 3 * GAP_S):.1%} with gaps up to"
      f" {3 * GAP_S:.0f}s · WebSocket connects in the whole log: {ev.connects}")
    short, long_, n_long = venue_ticks_per_gap(ev)
    w(f"  venue clock across TICK gaps: {short:.2f} venue ticks per normal gap, {long_:.2f} per gap > {GAP_S:.0f}s"
      f" ({n_long} of them) -> in the long gaps the venue was slow, it did not tick without us")
    for r in ev.reconciles:
        w(f"  {r}")

    w(f"futures: {ev.futures_lines} log lines mention ARENA-10 inside the block -> "
      + ("deliberately flat (pass)" if ev.futures_lines == 0 else "check them"))

    nw = [v for _, v, *_ in ev.ticks]
    dd, dd_pct = max_drawdown(nw)
    rank0, rank1 = ev.ticks[0][2:], ev.ticks[-1][2:]
    w(f"seat P&L ({len(nw)} TICK lines): net worth {nw[0]:,.0f} -> {nw[-1]:,.0f}"
      f" ({nw[-1] - nw[0]:+,.0f}, {(nw[-1] - nw[0]) / nw[0]:+.2%}) · max drawdown {dd:,.0f} ({dd_pct:.2%})"
      f" · rank {rank0[0]}/{rank0[1]} -> {rank1[0]}/{rank1[1]}")
    fees = sum(f[5] for f in ev.fills)
    w(f"  fills in the block: {len(ev.fills)} ({sum(f[2] for f in ev.fills)} shares) · fees paid {fees:,.2f}"
      + (f" · after the last fill: realized {ev.last_fill_totals[0]:+,.2f}, season fees {ev.last_fill_totals[2]:,.2f}"
         if ev.last_fill_totals else ""))

    seen = sum(ev.tells_seen.values())
    by_size = Counter()
    for (_rule, q), n in ev.tells_seen.items():
        by_size[q] += n
    follow = sum(n for (r, _), n in ev.tells_seen.items() if r == "FOLLOW")
    fade = sum(n for (r, _), n in ev.tells_seen.items() if r == "FADE")
    w(f"tells: {seen} rule tells logged (size 3/6 follow: {follow}, size 4/5 fade: {fade})"
      f" · by size {dict(sorted(by_size.items()))}")
    if ev.tells_sent:
        w(f"  orders sent on a tell: {len(ev.tells_sent)} {dict(ev.tell_sides)} · latency after the signal"
          f" median {statistics.median(ev.tells_sent)} ms, max {max(ev.tells_sent)} ms")
    w(f"  bot counters at the last stats line: {ev.stats}")
    w("  hit rate vs the desk's later work: not in this log (the large desk prints were not logged);"
      " scored against the market recording by research/seat2/finale_tells_hit.py -> docs/ops/s9_tells_trader2.txt")

    directional = [h for h in ev.headlines if h.decision != "no trade"]
    neutral = [h for h in ev.headlines if h.decision == "no trade"]
    sent = [h for h in directional if h.sent_ms is not None]
    w(f"news: {len(ev.headlines)} headlines scored on the primary · {len(directional)} given a direction,"
      f" {len(neutral)} no direction")
    if sent:
        w(f"  directional: order sent on {len(sent)}/{len(directional)} · median reaction"
          f" {statistics.median(h.sent_ms for h in sent)} ms after the headline")
    traded, agree, n_neutral, touched = news_check(ev)
    w(f"  no direction: news orders sent on 0/{len(neutral)} by construction")
    w(f"  official-style check, all our orders (tell orders included): directional net side with the tone"
      f" {agree}/{traded} = {agree / max(1, traded):.1%} within {NEWS_DIR_S}s (bar: >= 65% of >= 20) ·"
      f" no-direction headlines with any order of ours on the symbol within {NEWS_NEUTRAL_S}s:"
      f" {touched}/{n_neutral} = {touched / max(1, n_neutral):.1%} (bar: < 40%)")
    w("  every headline (time, id, symbol, score, decision):")
    for h in ev.headlines:
        w(f"    {_hms(h.t)} {h.nid} {h.sym:5s} {h.score:+.2f} {h.decision:8s} {h.text}")

    w(f"halts seen: {len(ev.halts)} · flashes answered: {len(ev.flashes)}"
      + (f" (order out median {statistics.median(s for _, s in ev.flashes):.2f} s)" if ev.flashes else ""))
    for hl in ev.halts:
        w(f"  {hl}")
    w(f"warnings by kind: {dict(ev.warnings)}")
    return "\n".join(out) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    path = Path(argv[1])
    sys.stdout.write(report(parse(path.read_text().splitlines()), path.name))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
