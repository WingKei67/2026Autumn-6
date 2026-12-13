"""Yao Zhao — turn a seat's live tape into a scripts/replay_session.py recording (read-only on the tape).

The bot's tape holds every frame the venue sent to the seat plus the bot's own outgoing orders ("out": true).
replay_session.py serves {"ts", "msg"} lines and skips only "aux" lines, so the outgoing orders must go.
The window should start at the process's connect time, because the venue sends FEE_SCHEDULE and SESSION_OPEN on
connect; a slice without them leaves the bot thinking the session is closed.

    python scripts/finale_wk_tape_to_replay.py <live_tape.jsonl> <out.jsonl> [--until HH:MM:SS] [--date 2026-12-06]
    python scripts/replay_session.py <out.jsonl> --port 8941 --wait-client
    EXCHANGE_URL=ws://127.0.0.1:8941 ARENA_TOKEN= W8_VENUES= TEAM_ID=6_rings_trader_1 PYTHONPATH=engine:. \\
        python -m team.trader_finale_wk          # run it from a scratch directory: it writes sessions/ there
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("tape")
    ap.add_argument("out")
    ap.add_argument("--until", default=None, help="local time HH:MM:SS to stop at (default: the whole tape)")
    ap.add_argument("--date", default="2026-12-06")
    a = ap.parse_args()
    t1 = datetime.fromisoformat(f"{a.date}T{a.until}").timestamp() if a.until else float("inf")
    n = 0
    with open(a.tape) as f, open(a.out, "w") as out:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("out") or r.get("aux"):
                continue
            if r["ts"] >= t1:
                break
            out.write(json.dumps({"ts": r["ts"], "msg": r["msg"]}) + "\n")
            n += 1
    print(f"{n} frames -> {a.out}")


if __name__ == "__main__":
    main()
