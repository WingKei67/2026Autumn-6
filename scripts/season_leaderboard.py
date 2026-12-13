#!/usr/bin/env python
"""Per-block, risk-adjusted results for every seat and team, rebuilt from the
leaderboard frames our own live tapes recorded (no course export needed).

Every leaderboard frame carries each seat's net worth at that tick. For each
graded block (the frame's season.week > 0 with scoring_counts) this script
takes every seat's equity path inside the block, samples it every 60 ticks the
way the season scorer does, and scores it with the course's own function
(engine/exchange/scoring.py: score_equity). A team is the sum of its seats.
It also prints the season-to-date standings the venue itself published at
the block's last frame.

    PYTHONPATH=engine:. python scripts/season_leaderboard.py sessions/live_6_rings_trader_3_2026*.jsonl
    ... --team 6_rings --top 10

Also reads the course's own recordings (session_week*.jsonl.gz) when they
carry leaderboard frames (week 2's does; weeks 3-4 and 7-10 don't).

Tapes of the same day are merged (restarts overlap; a tick is kept once).
Secondary-venue tapes (live_*_feed-*) are skipped: the leaderboard is the
primary's.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "engine")]

from exchange.scoring import score_equity  # noqa: E402

SNAPSHOT_TICKS = 60
MARK = '"type":"leaderboard"'


def team_of(seat: str) -> str:
    return re.sub(r"_(trader_\d+|broker\w*)$", "", seat)


def day_of(path: Path) -> str:
    m = re.search(r"_(\d{8})_\d{6}\.jsonl", path.name)
    return m.group(1) if m else "?"


def load(paths: list[Path]):
    """{(day, week): {"label", "eq": {seat: {tick: nw}}, "last": (tick, standings)}}"""
    blocks: dict = {}
    for p in sorted(paths):
        if "_feed-" in p.name:
            continue
        day = day_of(p)
        cur_week, cur_label = 0, ""
        with (gzip.open(p, "rt") if p.suffix == ".gz" else open(p)) as fh:
            for line in fh:
                if '"session_event"' in line and '"SESSION_OPEN"' in line:
                    # course recordings of early weeks: the frames carry no season block
                    try:
                        data = json.loads(line)["msg"].get("data") or {}
                    except (ValueError, KeyError):
                        continue
                    cur_week = data.get("week") or cur_week
                    cur_label = (data.get("scenario") or {}).get("label", cur_label)
                    continue
                if MARK not in line:
                    continue
                try:
                    m = json.loads(line)["msg"]
                except (ValueError, KeyError):
                    continue
                s = m.get("season") or {"week": cur_week, "label": cur_label}
                wk = s.get("week") or 0
                if not wk or not s.get("scoring_counts", True):
                    continue
                b = blocks.setdefault((day, wk), {"label": s.get("label", ""), "eq": defaultdict(dict),
                                                  "last": (-1, [])})
                tick = int(m.get("tick") or 0)
                for x in (m.get("traders") or []) + (m.get("brokers") or []):
                    if x.get("net_worth") is not None:
                        b["eq"][x["team_id"]][tick] = float(x["net_worth"])
                if tick > b["last"][0]:
                    b["last"] = (tick, s.get("standings") or [])
    return blocks


def sample(path: dict[int, float], ticks: list[int]) -> list[float]:
    """The seat's net worth at each snapshot tick (last value at or before it;
    a seat not yet seen is flat at its first value, as the scorer pads)."""
    have = sorted(path)
    out, i, cur = [], 0, path[have[0]]
    for t in ticks:
        while i < len(have) and have[i] <= t:
            cur = path[have[i]]
            i += 1
        out.append(cur)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("tapes", nargs="+", type=Path)
    ap.add_argument("--team", default="6_rings")
    ap.add_argument("--top", type=int, default=8)
    a = ap.parse_args()
    blocks = load(a.tapes)
    season: dict[str, list[float]] = defaultdict(list)
    for (day, wk), b in sorted(blocks.items()):
        all_ticks = sorted({t for p in b["eq"].values() for t in p})
        if len(all_ticks) < 2:
            continue
        snaps = list(range(all_ticks[0], all_ticks[-1] + 1, SNAPSHOT_TICKS))
        seats = {s: sample(p, snaps) for s, p in b["eq"].items() if p}
        teams: dict[str, list[float]] = defaultdict(lambda: [0.0] * len(snaps))
        for s, eq in seats.items():
            if s.startswith(("house_", "flow_")):
                continue
            teams[team_of(s)] = [x + y for x, y in zip(teams[team_of(s)], eq)]
        rows = []
        for t, eq in teams.items():
            m = score_equity(eq)
            rows.append((m["risk_adjusted"], t, eq[-1] - eq[0], m))
            season[t].append(m["risk_adjusted"])
        rows.sort(reverse=True)
        print(f"\n=== {day} week {wk}: {b['label'][:70]}")
        print(f"    {len(snaps)} snapshots · {len(teams)} teams · our tape saw ticks "
              f"{all_ticks[0]}-{all_ticks[-1]}")
        print(f"    {'rank':>4} {'team':<26} {'P&L $':>11} {'return':>8} {'vol/snap':>9} {'maxDD':>7} "
              f"{'risk-adj':>9}")
        for i, (ra, t, pnl, m) in enumerate(rows, 1):
            if i <= a.top or t == a.team:
                print(f"    {i:>4} {t:<26} {pnl:>+11,.0f} {100 * m['cumulative_return']:>7.2f}% "
                      f"{100 * m['vol']:>8.3f}% {100 * m['max_drawdown']:>6.2f}% {ra:>+9.3f}"
                      + ("   <== us" if t == a.team else ""))
        print(f"    {a.team} seats:")
        for s in sorted(x for x in seats if team_of(x) == a.team):
            eq = seats[s]
            m = score_equity(eq)
            print(f"      {s:<24} P&L {eq[-1] - eq[0]:>+10,.0f} · return {100 * m['cumulative_return']:+.2f}% "
                  f"· maxDD {100 * m['max_drawdown']:.2f}% · risk-adj {m['risk_adjusted']:+.3f}")
        ours = [r for r in b["last"][1] if team_of(r["team_id"]) == a.team]
        if ours:
            print("    venue's season-to-date standings at the block's last frame: "
                  + ", ".join(f"{r['team_id'].rsplit('_', 1)[-1]} rank {r.get('rank')} "
                              f"ra {r['risk_adjusted']:+.3f}" for r in ours))
    print("\n=== season over the blocks above: mean team block score")
    means = sorted(((statistics.mean(v), t, v) for t, v in season.items()), reverse=True)
    for i, (mu, t, v) in enumerate(means, 1):
        if i <= a.top or t == a.team:
            sd = statistics.pstdev(v) if len(v) > 1 else 0.0
            print(f"    {i:>4} {t:<26} mean {mu:+.3f} · sd {sd:.3f} · blocks {len(v)} "
                  f"[{', '.join(f'{x:+.2f}' for x in v)}]" + ("   <== us" if t == a.team else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
