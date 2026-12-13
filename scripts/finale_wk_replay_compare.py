"""Yao Zhao — compare the trader_1 bot's decisions in a scripts/replay_session.py replay with its live decisions.

    python scripts/finale_wk_replay_compare.py <live decisions.jsonl> <replay decisions.jsonl> --from HH:MM:SS --until HH:MM:SS

The replay serves the seat's own tape (scripts/finale_wk_tape_to_replay.py) on the primary only, with no fills and a
fresh risk state, so differences in what was SENT (risk refusals) are expected. The test is whether the same frames
produce the same desk-tell and news DECISIONS. Clocks are aligned on the first headline both runs saw.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime


def load(path, venue="primary"):
    out = []
    with open(path, "rb") as fh:
        for raw in fh:
            if b'"finale"' not in raw:
                continue
            try:
                r = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if r.get("kind") == "finale" and r.get("venue", venue) == venue:
                out.append(r)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("live"); ap.add_argument("replay")
    ap.add_argument("--from", dest="t0", required=True); ap.add_argument("--until", dest="t1", required=True)
    ap.add_argument("--date", default="2026-12-06")
    a = ap.parse_args()
    t0 = datetime.fromisoformat(f"{a.date}T{a.t0}").timestamp(); t1 = datetime.fromisoformat(f"{a.date}T{a.t1}").timestamp()
    live = [r for r in load(a.live) if t0 <= r["ts"] < t1]
    rep = load(a.replay)
    ln = {r.get("headline"): r for r in live if r.get("what") == "news_in"}
    rn = {r.get("headline"): r for r in rep if r.get("what") == "news_in"}
    common = [h for h in ln if h in rn]
    off = rn[common[0]]["ts"] - ln[common[0]]["ts"] if common else 0.0
    print(f"window {a.t0}-{a.t1} · clock offset (replay - live) {off:,.1f} s from the first common headline")
    print(f"headlines: live {len(ln)}, replay {len(rn)}, common {len(common)}, same decision "
          f"{sum(ln[h].get('decision') == rn[h].get('decision') for h in common)}/{len(common)}")
    for h in common:
        print(f"   {ln[h]['t'][:8]} {ln[h].get('symbol'):5} live {ln[h].get('decision'):4} replay {rn[h].get('decision'):4} | {h[:60]}")
    ld = [r for r in live if r.get("what") == "desk"]
    rd = [r for r in rep if r.get("what") == "desk" and t0 <= r["ts"] - off < t1]
    used, match = set(), 0
    for r in ld:
        for i, x in enumerate(rd):
            if i not in used and x["symbol"] == r["symbol"] and x["side"] == r["side"] and abs(x["ts"] - off - r["ts"]) <= 1.5:
                used.add(i); match += 1
                break
    print(f"desk decisions on the primary: live {len(ld)} (sent {sum(bool(r.get('sent')) for r in ld)}), "
          f"replay {len(rd)} (sent {sum(bool(r.get('sent')) for r in rd)}) · same symbol+side within 1.5 s: {match} "
          f"= {100 * match / max(1, len(ld)):.0f} % of live, {100 * match / max(1, len(rd)):.0f} % of replay")
    print("live by side:", dict(Counter(r["side"] for r in ld)), "· replay by side:", dict(Counter(r["side"] for r in rd)))


if __name__ == "__main__":
    main()
