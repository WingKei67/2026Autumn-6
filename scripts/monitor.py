#!/usr/bin/env python
"""Health view and post-mortem over a decision log (team/decision_log.py).

    python scripts/monitor.py --follow                 # live: the newest sessions/decisions_*.jsonl
    python scripts/monitor.py FILE --at 14:32          # what was the bot thinking at 14:32?
    python scripts/monitor.py FILE --at 14:32:10 --window 20
    python scripts/monitor.py FILE --summary           # the session in numbers

--follow redraws once a second from the latest `state` line (P&L, positions,
quota, connectivity per venue, risk state, latency) and the last decisions.
A state line older than 5 s turns the header red: the bot is stuck or gone.

--at reconstructs one moment from the log alone: the last `state` line at or
before that time (what the bot knew) and every decision within +-window
seconds of it (what it did and why).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table

STALE_S = 5.0
DECISION_KINDS = ("signal", "order", "block", "fill", "reject", "link", "event", "ipo")


def newest(root: Path = Path("sessions")) -> Path | None:
    files = sorted(root.rglob("decisions_*.jsonl"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def read(path: Path) -> list[dict[str, Any]]:
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue                              # a half-written last line
    return out


def at_seconds(rec: dict) -> float:
    """Seconds since local midnight of the record (its `t` field)."""
    h, m, s = rec["t"].split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def parse_hms(s: str) -> float:
    parts = [float(x) for x in s.split(":")]
    while len(parts) < 3:
        parts.append(0.0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def describe(r: dict) -> str:
    """One decision line, human-readable."""
    k = r["kind"]
    if k == "signal":
        return f"SIGNAL {r['side']} {r['qty']} {r['symbol']} @ {r['price']} ({r.get('why', '')})"
    if k == "order":
        return (f"ORDER [{r['venue']}] {r['side']} {r['qty']} {r['symbol']} @ {r['price']} "
                f"{r.get('type', '')} — {r.get('why', '')}")
    if k == "block":
        return (f"RISK {'BLOCK' if not r['allowed'] else 'TRIM'} [{r['venue']}] {r['side']} {r['qty']} "
                f"{r['symbol']} -> {r['allowed']} ({r.get('reason', '')})")
    if k == "fill":
        return (f"FILL [{r['venue']}] {r['side']} {r['qty']} {r['symbol']} @ {r['price']} fee {r.get('fee')} "
                f"pos {r.get('pos')} P&L {r.get('strategy_pnl')}")
    if k == "reject":
        return f"REJECT [{r['venue']}] {r.get('code')} {r.get('symbol') or ''}: {r.get('msg')}"
    if k == "link":
        return (f"LINK {r['leader']}->{r['follower']} leader {r['r_bp']:+.1f}bp lag {r['lag']} "
                f"sign {r['sign']:+d}: {r['outcome']}")
    if k == "event":
        return f"EVENT {r['event']}: {r.get('msg', '')}"
    if k == "ipo":
        return f"IPO bid {r['qty']} {r['symbol']} @ {r['max_price']} (want {r['want']})"
    if k == "log":
        return f"{r.get('level', '')} {r.get('msg', '')}"
    return json.dumps(r)


def state_lines(st: dict) -> list[str]:
    q, risk, lat = st.get("quota", {}), st.get("risk", {}), st.get("lat_us", {})
    sent = q.get("sent", 0) or 0
    lines = [
        f"session {'OPEN' if st.get('session_open') else 'closed'}{' (auction)' if st.get('auction') else ''}"
        f" · books {'synced' if st.get('books_ready') else 'NOT synced'}",
        f"cash ${st.get('cash', 0):,.2f} · net worth ${st.get('nw') or 0:,.2f} · strategy P&L "
        f"{st.get('strategy_pnl')} (peak {st.get('peak_pnl')}) · kill switch {'ON' if st.get('kill_switch') else 'off'}",
        f"risk: kill {'ON (' + risk.get('reason', '') + ')' if risk.get('killed') else 'off'} · "
        f"reduce-only {'ON' if risk.get('reduce_only') else 'off'} · session P&L {risk.get('session_pnl')} · "
        f"reduce {risk.get('sym_reduce') or '-'} · blocked {risk.get('blocked') or '-'}",
        f"quota: {sent} sent · {q.get('quota_rejects', 0)} quota rejects "
        f"({100 * (q.get('quota_rejects', 0) or 0) / max(1, sent):.1f}%) · {q.get('rejects', 0)} other rejects"
        f" · tokens {q.get('tokens')} @ {q.get('rate')}/s · throttled {q.get('throttled', 0)}",
        f"latency: on_tick p50 {lat.get('tick_p50')}us p99 {lat.get('tick_p99')}us · ingest p50 "
        f"{lat.get('ingest_p50')}us p99 {lat.get('ingest_p99')}us",
        "positions: " + (", ".join(f"{s} {q:+d}" for s, q in sorted(st.get("positions", {}).items())) or "flat"),
        f"plans: {st.get('plans') or '-'} · flashes: {st.get('flashes') or '-'} · halted: {st.get('halted') or '-'}",
        "venues: " + " · ".join(
            f"{name} {'UP' if v.get('up') else 'DOWN'}"
            + (f" (last frame {v['last_frame_s']}s ago)" if "last_frame_s" in v else
               f" sent {v.get('sent')} fills {v.get('fills')} rejects {v.get('rejects')}")
            for name, v in (st.get("conn") or {}).items()),
        f"links: {st.get('links') or '-'}",
    ]
    return lines


# ── --at ─────────────────────────────────────────────────────────────────────
def reconstruct(recs: list[dict], when: float, window: float) -> list[str]:
    state = None
    for r in recs:
        if r.get("kind") == "state" and at_seconds(r) <= when:
            state = r
    out = []
    if state is None:
        out.append("no state line at or before that time")
    else:
        out.append(f"── what the bot knew at {state['t']} (tick {state['tick']}) ──")
        out += ["  " + x for x in state_lines(state)]
        mids = state.get("mids") or {}
        if mids:
            out.append("  marks: " + ", ".join(f"{s} {m:.2f}" for s, m in sorted(mids.items())))
    out.append(f"── what it did within ±{window:.0f}s ──")
    n = 0
    for r in recs:
        if r.get("kind") in ("state", "start"):
            continue
        dt = at_seconds(r) - when
        if abs(dt) <= window:
            out.append(f"  {r['t']} t{r.get('tick')} {describe(r)}")
            n += 1
    if not n:
        out.append("  (nothing: no signal, order, fill, event or log line in the window)")
    return out


# ── --summary ────────────────────────────────────────────────────────────────
def summary(recs: list[dict]) -> list[str]:
    kinds = Counter(r.get("kind") for r in recs)
    orders = [r for r in recs if r.get("kind") == "order"]
    fills = [r for r in recs if r.get("kind") == "fill"]
    states = [r for r in recs if r.get("kind") == "state"]
    by_venue = Counter(r["venue"] for r in orders)
    fills_venue = Counter(r["venue"] for r in fills)
    rejects = Counter((r["venue"], r.get("code")) for r in recs if r.get("kind") == "reject")
    blocks = Counter(r.get("reason") for r in recs if r.get("kind") == "block")
    links = Counter(r.get("outcome") for r in recs if r.get("kind") == "link")
    why = Counter((r.get("why") or "").split(":")[0].split(" lag")[0] for r in orders)
    out = [f"{len(recs):,} lines · {dict(kinds)}"]
    if states:
        first, last = states[0], states[-1]
        span = last["ts"] - first["ts"]
        up = sum(1 for s in states if (s.get("conn") or {}).get("primary", {}).get("last_frame_s", 99) < STALE_S)
        out.append(f"span {first['t']} -> {last['t']} ({span / 60:.1f} min) · primary feed live in "
                   f"{100 * up / len(states):.0f}% of state lines")
        q = last.get("quota", {})
        out.append(f"final: cash ${last.get('cash', 0):,.2f} · strategy P&L {last.get('strategy_pnl')} · "
                   f"sent {q.get('sent')} · quota rejects {q.get('quota_rejects')} · rejects {q.get('rejects')}")
        p50 = [s["lat_us"]["tick_p50"] for s in states if (s.get("lat_us") or {}).get("tick_p50") is not None]
        p99 = [s["lat_us"]["tick_p99"] for s in states if (s.get("lat_us") or {}).get("tick_p99") is not None]
        if p50:
            out.append(f"on_tick latency over the session: median of p50s {statistics.median(p50):.1f}us, "
                       f"worst p99 {max(p99):.1f}us")
    out.append(f"orders by venue: {dict(by_venue) or '-'} · fills by venue: {dict(fills_venue) or '-'}")
    out.append(f"orders by reason: {dict(why) or '-'}")
    out.append(f"rejects: {dict(rejects) or '-'} · risk blocks: {dict(blocks) or '-'}")
    out.append(f"lead-lag triggers: {dict(links) or '-'}")
    # event -> our first order on that symbol (the flash check)
    react = defaultdict(list)
    for i, r in enumerate(recs):
        if r.get("kind") == "event" and r.get("event") == "FLASH":
            sym = (r.get("data") or {}).get("symbol")
            nxt = next((o for o in recs[i + 1:] if o.get("kind") == "order" and o.get("symbol") == sym
                        and o["ts"] - r["ts"] <= 5.0), None)
            react[sym].append(round(nxt["ts"] - r["ts"], 2) if nxt else None)
    if react:
        out.append(f"FLASH reactions (s, None = no order within 5 s): {dict(react)}")
    return out


# ── --follow ─────────────────────────────────────────────────────────────────
def render(path: Path, recs: list[dict], now: float | None = None):
    st = next((r for r in reversed(recs) if r.get("kind") == "state"), None)
    age = (now or time.time()) - st["ts"] if st else float("inf")
    ok = age < STALE_S
    title = (f"[bold {'green' if ok else 'red'}]{'HEALTHY' if ok else 'STALE'}[/] · {path.name} · "
             f"last state {age:.1f}s ago" + (f" · tick {st['tick']}" if st else ""))
    body = "\n".join(state_lines(st)) if st else "no state line yet"
    t = Table(show_header=True, header_style="bold", expand=True)
    t.add_column("time", width=12)
    t.add_column("decision")
    for r in [r for r in recs if r.get("kind") in DECISION_KINDS][-14:]:
        style = {"fill": "green", "reject": "red", "block": "yellow", "event": "cyan"}.get(r["kind"], "")
        t.add_row(r["t"], f"[{style}]{describe(r)}[/]" if style else describe(r))
    return Group(Panel(body, title=title), Panel(t, title="last decisions"))


def follow(path: Path | None) -> None:
    console = Console()
    with Live(console=console, refresh_per_second=2, screen=False) as live:
        while True:
            p = path or newest()
            if p is None:
                live.update(Panel("no sessions/decisions_*.jsonl yet"))
            else:
                live.update(render(p, read(p)))
            time.sleep(1.0)


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("file", nargs="?", type=Path, help="decisions_*.jsonl (default: the newest)")
    ap.add_argument("--follow", action="store_true")
    ap.add_argument("--at", help="HH:MM[:SS] local time")
    ap.add_argument("--window", type=float, default=30.0)
    ap.add_argument("--summary", action="store_true")
    ap.add_argument("--svg", type=Path, help="also save the health view as an SVG screenshot")
    args = ap.parse_args(list(argv) if argv is not None else None)
    if args.follow:
        try:
            follow(args.file)
        except KeyboardInterrupt:
            pass
        return 0
    path = args.file or newest()
    if path is None:
        print("no decision log found", file=sys.stderr)
        return 1
    recs = read(path)
    if args.at:
        print("\n".join(reconstruct(recs, parse_hms(args.at), args.window)))
    if args.summary or not args.at:
        print("\n".join(summary(recs)))
    if args.svg or (not args.at and not args.summary):
        con = Console(record=bool(args.svg), width=110)
        con.print(render(path, recs, now=recs[-1]["ts"] if args.svg and recs else None))
        if args.svg:
            con.save_svg(str(args.svg), title=f"scripts/monitor.py {path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
