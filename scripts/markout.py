"""
markout.py — where did a session's P&L go? Split one team's fills into
fees, slippage and markout, around each CALENDAR_EVENT and in quiet time.

  * slippage  backward as-of join: the last two-sided quote at or before the
              fill (what we saw when we crossed). $ = side x (px - mid) x qty
  * markout   forward as-of join: the first two-sided quote at or after
              fill + h seconds. $ = side x (mid_later - px) x qty
              (+ = the price went our way after we traded)
  * fees      taker fee when we were the taker, minus the maker rebate
  * window    "event <kind> <pct>" for fills within --window s after a
              CALENDAR_EVENT, else "quiet"

A one-sided book (the ask side vanishes at an event) is no quote: the
prevailing quote is the last one with both sides.

Usage:
    python scripts/markout.py sessions/live_<team>_<start>.jsonl --team <team_id>
    python scripts/markout.py <tape.jsonl[.gz]> --team <team_id> --fills
"""

from __future__ import annotations

import argparse
import gzip
import json
import pathlib

import pandas as pd

HORIZONS = (1, 5, 30, 60)       # markout horizons, seconds of tape time


def load(path: pathlib.Path, team: str):
    """Quotes, our fills and the calendar events from one tape."""
    quotes, fills, events = [], [], []
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt") as fh:
        for line in fh:
            rec = json.loads(line)
            if rec.get("out"):
                continue
            msg, ts = rec.get("msg") or {}, float(rec["ts"])
            kind = msg.get("type")
            if kind == "book_snapshot":
                if msg.get("bids") and msg.get("asks"):
                    bid, ask = msg["bids"][0][0], msg["asks"][0][0]
                    quotes.append((ts, msg["symbol"], bid, ask, (bid + ask) / 2))
            elif kind == "trade_execution" and team in (msg["buyer_id"], msg["seller_id"]):
                side = 1 if msg["buyer_id"] == team else -1
                notional = msg["price"] * msg["quantity"]
                if msg.get("taker_id") == team:
                    fee = msg["fee"]
                elif msg.get("maker_id") == team:
                    fee = -msg.get("maker_rebate", 0.0)
                else:                                   # older tapes: the aggressor pays
                    fee = msg["fee"] if msg["aggressor"] == ("buy" if side > 0 else "sell") else 0.0
                fills.append((ts, msg["symbol"], side, msg["quantity"], msg["price"], notional, fee))
            elif kind == "session_event" and msg.get("event") == "CALENDAR_EVENT":
                d = msg.get("data") or {}
                events.append((ts, f"event {d.get('kind', '?')} {float(d.get('pct') or 0):+.1%}"))
    q = pd.DataFrame(quotes, columns=["ts", "symbol", "bid", "ask", "mid"]).sort_values("ts")
    f = pd.DataFrame(fills, columns=["ts", "symbol", "side", "qty", "px", "notional", "fee"]).sort_values("ts")
    e = pd.DataFrame(events, columns=["ts", "window"]).sort_values("ts")
    return q, f, e


def markout(q: pd.DataFrame, f: pd.DataFrame, e: pd.DataFrame, window: float) -> pd.DataFrame:
    """One row per fill: slippage, fee and markout at each horizon, in dollars."""
    out = pd.merge_asof(f, q[["ts", "symbol", "mid"]], on="ts", by="symbol", direction="backward")
    out["slip"] = out["side"] * (out["px"] - out["mid"]) * out["qty"]
    out["slip_bp"] = 1e4 * out["side"] * (out["px"] - out["mid"]) / out["mid"]
    for h in HORIZONS:
        later = out[["ts", "symbol"]].assign(ts=out["ts"] + h)
        later = pd.merge_asof(later.reset_index().sort_values("ts"), q[["ts", "symbol", "mid"]],
                              on="ts", by="symbol", direction="forward").set_index("index").sort_index()
        out[f"mo{h}"] = out["side"] * (later["mid"] - out["px"]) * out["qty"]
    if e.empty:
        out["window"] = "quiet"
    else:
        ev = pd.merge_asof(out[["ts"]], e.rename(columns={"ts": "ev_ts"}),
                           left_on="ts", right_on="ev_ts", direction="backward")
        recent = (out["ts"] - ev["ev_ts"]) <= window
        out["window"] = ev["window"].where(recent, "quiet").fillna("quiet")
    return out


def summarise(rows: pd.DataFrame, by: list[str]) -> pd.DataFrame:
    cols = {"fills": ("qty", "size"), "shares": ("qty", "sum"), "notional": ("notional", "sum"),
            "fees": ("fee", "sum"), "slippage": ("slip", "sum"), "slip_bp": ("slip_bp", "mean")}
    cols.update({f"markout_{h}s": (f"mo{h}", "sum") for h in HORIZONS})
    return rows.groupby(by).agg(**cols).round(2)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("tape", type=pathlib.Path)
    ap.add_argument("--team", required=True, help="team_id whose fills to analyse")
    ap.add_argument("--window", type=float, default=60.0, help="seconds after an event that count as the event")
    ap.add_argument("--fills", action="store_true", help="print every fill")
    args = ap.parse_args()

    q, f, e = load(args.tape, args.team)
    if f.empty:
        raise SystemExit(f"no fills for {args.team} on {args.tape}")
    rows = markout(q, f, e, args.window)
    rows["side_name"] = rows["side"].map({1: "buy", -1: "sell"})
    pd.set_option("display.width", 200)
    pd.set_option("display.max_columns", 30)
    t0 = q["ts"].min() if not q.empty else rows["ts"].min()
    for ts, name in e.itertuples(index=False):
        print(f"{ts - t0:8.1f}s  {name}")
    print(f"\n{args.team}: {len(rows)} fills on {rows['symbol'].nunique()} symbols, "
          f"fees {rows['fee'].sum():,.2f}, slippage {rows['slip'].sum():,.2f} "
          f"(slippage + fees are what crossing cost; markout is whether the trade was right)\n")
    print(summarise(rows, ["window", "side_name"]).to_string(), "\n")
    print(summarise(rows, ["window", "symbol"]).to_string())
    if args.fills:
        show = rows.assign(t=rows["ts"] - t0)[["t", "window", "symbol", "side_name", "qty", "px", "mid",
                                               "slip_bp", "fee"] + [f"mo{h}" for h in HORIZONS]]
        print("\n" + show.round(2).to_string(index=False))


if __name__ == "__main__":
    main()
