#!/usr/bin/env python
"""Read-only finale dashboard: the bot's own local files, nothing else (no network, no orders, no secrets).

    python scripts/finale_monitor.py --team <seat id>              # live, redraws every 2 s
    python scripts/finale_monitor.py --team <seat id> --once       # one snapshot (and --json for a file)
    python scripts/finale_monitor.py --dir research/phase5/results/e2e_12min --team e2e_finale --once

Sources (all written by the running bot under --dir, default sessions/):
  decisions_<team>_*.jsonl       the bot's structured log: a `state` line every second, every finale decision
  live_<team>_*.jsonl            the PRIMARY tape: every frame the venue sent us + every order we sent
  live_<team>_<venue>_*.jsonl    one tape per secondary venue
Every figure is labelled with where it comes from:
  [EXCHANGE]  what the venue told us (acks, rejects, fills, fees, PortfolioUpdate positions / cash, events)
  [BOT]       the bot's own counters and decisions (state lines)
  [ESTIMATE]  our reconstruction of the Part A metrics from public prints and marks. NOT the official grade:
              the grader uses the venue's recording and a hidden rule / headline labels we do not see.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import time
from collections import defaultdict, deque
from pathlib import Path

DESK = "house_desk"


class Tail:
    """Incrementally read a growing JSONL file."""

    def __init__(self, path: str) -> None:
        self.path, self.pos, self.buf = path, 0, ""

    def lines(self):
        try:
            with open(self.path, encoding="utf-8", errors="replace") as fh:
                fh.seek(self.pos)
                data = fh.read()
                self.pos = fh.tell()
        except OSError:
            return
        data = self.buf + data
        parts = data.split("\n")
        self.buf = parts.pop()
        for line in parts:
            if line.strip():
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue


class Monitor:
    def __init__(self, root: Path, team: str) -> None:
        self.root, self.team = root, team
        self.tails: dict[str, Tail] = {}
        self.state: dict = {}
        self.first_open: float | None = None
        self.up = defaultdict(lambda: [0, 0])               # venue -> [up samples, samples] since the open
        self.pnl_peak, self.max_dd, self.pnl_path = 0.0, 0.0, deque(maxlen=20000)
        self.dec = defaultdict(lambda: defaultdict(int))    # venue -> counters from finale lines
        self.desk_pending: dict[str, list] = defaultdict(list)   # venue -> [t, symbol, side] awaiting the run
        self.desk_est = defaultdict(lambda: [0, 0])         # venue -> [estimated moments, estimated right]
        self.news_pending: list = []                        # [t, venue, symbol, side, mid0]
        self.news_est = [0, 0, 0]                           # [evaluated, right, no move]
        self.news_in = defaultdict(int)                     # decision -> count
        self.lat_desk, self.lat_news = deque(maxlen=2000), deque(maxlen=2000)
        self.last_small: dict[tuple, float] = {}            # (venue, symbol) -> ts of the last small desk print
        self.acks = defaultdict(int)
        self.sent = defaultdict(int)
        self.rejects = defaultdict(lambda: defaultdict(int))
        self.fills = defaultdict(int)
        self.fees = defaultdict(float)
        self.rebates = defaultdict(float)
        self.pf: dict[str, dict] = {}                       # venue -> latest PortfolioUpdate {positions, cash}
        self.mids = defaultdict(dict)                       # venue -> symbol -> mid
        self.events = defaultdict(int)
        self.risk_events = []                               # MARGIN / LIQUIDATION / KILL lines

    # ── files ──────────────────────────────────────────────────────────
    def _discover(self) -> None:
        dec = sorted(glob.glob(str(self.root / f"decisions_{self.team}_*.jsonl")))
        if dec:
            self.tails.setdefault("decisions", Tail(dec[-1]))
            stamp = dec[-1].rsplit("_", 2)[-2] + "_" + dec[-1].rsplit("_", 1)[-1].split(".")[0]
        else:
            stamp = "*"
        for f in glob.glob(str(self.root / f"live_{self.team}_*{stamp}.jsonl")):
            name = Path(f).stem[len(f"live_{self.team}_"):]
            venue = "primary" if name == stamp else name[: -len(stamp) - 1]
            self.tails.setdefault(f"tape:{venue}", Tail(f))

    def poll(self) -> None:
        self._discover()
        for key, tail in list(self.tails.items()):
            if key == "decisions":
                for r in tail.lines():
                    self._decision(r)
            else:
                venue = key.split(":", 1)[1]
                for r in tail.lines():
                    self._tape(venue, r)
        now = self.state.get("ts", time.time())
        self._settle_news(now)

    # ── the decision log ───────────────────────────────────────────────
    def _decision(self, r: dict) -> None:
        k = r.get("kind")
        if k == "state":
            self.state = r
            if self.first_open is None and r.get("session_open"):
                self.first_open = r.get("ts")
            if self.first_open is not None:
                for v, c in (r.get("conn") or {}).items():
                    self.up[v][0] += int(bool(c.get("up")))
                    self.up[v][1] += 1
            pnl = (r.get("risk") or {}).get("session_pnl")
            if pnl is not None:
                self.pnl_path.append(pnl)
                self.pnl_peak = max(self.pnl_peak, pnl)
                self.max_dd = max(self.max_dd, self.pnl_peak - pnl)
        elif k == "finale":
            w, v = r.get("what"), r.get("venue", "?")
            if w == "news_in":
                self.news_in[r.get("decision", "none")] += 1
                return
            self.dec[v][f"{w}_{'sent' if r.get('sent') else 'not_sent'}"] += 1
            if r.get("sent") and r.get("latency_ms") is not None and w == "news":
                self.lat_news.append(r["latency_ms"])
            if r.get("sent") and w == "desk":
                self.desk_pending[v].append([r.get("ts", 0), r.get("symbol"), r.get("side")])
            if r.get("sent") and w == "news":
                mid0 = self.mids[v].get(r.get("symbol"))
                self.news_pending.append([r.get("ts", 0), v, r.get("symbol"), r.get("side"), mid0])
        elif k == "event":
            self.events[r.get("event")] += 1
            if r.get("event") == "SESSION_OPEN" and self.first_open is None:
                self.first_open = r.get("ts")

    # ── a venue tape ───────────────────────────────────────────────────
    def _tape(self, v: str, r: dict) -> None:
        m, ts = r.get("msg") or {}, r.get("ts", 0)
        t = m.get("type")
        if r.get("out"):
            self.sent[v] += 1
            t0 = self.last_small.get((v, m.get("symbol")))
            if t0 is not None and 0 <= ts - t0 <= 2.0:        # tell's first print -> our order, from the tape
                self.lat_desk.append(round(1e3 * (ts - t0), 1))
        elif t == "order_ack" and m.get("team_id") == self.team:
            self.acks[v] += 1
        elif t == "error":
            self.rejects[v][m.get("code", "?")] += 1
        elif t == "trade_execution":
            me = self.team
            if me in (m.get("buyer_id"), m.get("seller_id")):
                self.fills[v] += 1
                if m.get("taker_id") == me:
                    self.fees[v] += float(m.get("fee") or 0)
                elif m.get("maker_id") == me:
                    self.rebates[v] += float(m.get("maker_rebate") or 0)
            elif DESK in (m.get("buyer_id"), m.get("seller_id")) and int(m.get("quantity", 0)) <= 8:
                if ts - self.last_small.get((v, m.get("symbol")), -1e9) > 0.3:
                    self.last_small[(v, m.get("symbol"))] = ts
            elif DESK in (m.get("buyer_id"), m.get("seller_id")) and int(m.get("quantity", 0)) >= 12:
                side = "buy" if m.get("buyer_id") == DESK else "sell"
                keep = []
                for p in self.desk_pending[v]:               # the desk's large order 1-6 s after our tell order
                    if p[1] == m.get("symbol") and p[0] + 1.0 <= ts <= p[0] + 6.0:
                        self.desk_est[v][0] += 1
                        self.desk_est[v][1] += int(p[2] == side)
                    elif ts <= p[0] + 6.0:
                        keep.append(p)
                self.desk_pending[v] = keep
        elif t == "book_snapshot":
            if m.get("bids") and m.get("asks"):
                self.mids[v][m["symbol"]] = (m["bids"][0][0] + m["asks"][0][0]) / 2
        elif t == "portfolio_update" and m.get("team_id") == self.team:
            self.pf[v] = {"positions": {s: int(q) for s, q in (m.get("positions") or {}).items() if q},
                          "cash": m.get("cash"), "margin": {k: m[k] for k in m if "margin" in k.lower()}}
        elif t == "session_event":
            ev = str(m.get("event"))
            if any(w in ev.upper() for w in ("MARGIN", "LIQUIDAT")):
                self.risk_events.append((ts, v, ev))

    def _settle_news(self, now: float) -> None:
        keep = []
        for p in self.news_pending:
            t, v, sym, side, mid0 = p
            if now < t + 60.0:
                keep.append(p)
                continue
            mid1 = self.mids[v].get(sym)
            if not (mid0 and mid1):
                continue
            ret = mid1 / mid0 - 1
            self.news_est[0] += 1
            if abs(ret) < 5e-4:
                self.news_est[2] += 1
            else:
                self.news_est[1] += int((ret > 0) == (side == "buy"))
        self.news_pending = keep

    # ── the view ───────────────────────────────────────────────────────
    def snapshot(self) -> dict:
        s = self.state
        risk, fin, conn = s.get("risk") or {}, s.get("finale") or {}, s.get("conn") or {}
        mids = s.get("mids") or {}
        venues = sorted(set(conn) | set(self.acks) | set(self.sent) | set(self.pf) | {"primary"})
        exposure = {}
        for v in venues:
            pos = (self.pf.get(v) or {}).get("positions", {})
            gross = sum(abs(q) * mids.get(sym, self.mids[v].get(sym, 0.0)) for sym, q in pos.items())
            net = sum(q * mids.get(sym, self.mids[v].get(sym, 0.0)) for sym, q in pos.items())
            cash = (self.pf.get(v) or {}).get("cash")
            exposure[v] = {"positions": pos, "gross_usd": round(gross, 2), "net_usd": round(net, 2), "cash": cash,
                           "equity_at_mids": round(cash + net, 2) if cash is not None else None,
                           "margin": (self.pf.get(v) or {}).get("margin")}
        arena = {v: e["positions"].get("ARENA10", 0) for v, e in exposure.items()}
        pct = lambda a, b: round(100 * a / b, 1) if b else None
        q = lambda xs, f: round(sorted(xs)[min(len(xs) - 1, int(f * len(xs)))], 1) if xs else None
        recon = {}
        prim_state = s.get("positions") or {}
        prim_pf = (self.pf.get("primary") or {}).get("positions")
        recon["primary"] = ("OK" if prim_pf is not None and prim_state == prim_pf
                            else "UNKNOWN (no PortfolioUpdate yet)" if prim_pf is None else "MISMATCH")
        return {
            "as_of": time.strftime("%H:%M:%S", time.localtime(s.get("ts", time.time()))),
            "EXCHANGE": {
                "acks": dict(self.acks), "orders_sent_on_tape": dict(self.sent), "fills": dict(self.fills),
                "rejects": {v: dict(c) for v, c in self.rejects.items()},
                "fees_paid": {v: round(x, 2) for v, x in self.fees.items()},
                "rebates": {v: round(x, 2) for v, x in self.rebates.items()},
                "exposure_by_venue": exposure, "ARENA10_position": arena,
                "margin_or_liquidation_events": self.risk_events[-5:],
            },
            "BOT": {
                "connection": {v: {"up": c.get("up"), "last_frame_s": c.get("last_frame_s"),
                                   "connects": c.get("connects"), "sent": c.get("sent"),
                                   "quota_rejects": c.get("quota_rejects"),
                                   "uptime_since_open_pct": pct(*self.up[v])} for v, c in conn.items()},
                "kill_switch": {"killed": risk.get("killed"), "reason": risk.get("reason"),
                                "reduce_only": risk.get("reduce_only"), "blocked": risk.get("blocked")},
                "equity": {"cash_primary": s.get("cash"),
                           "session_pnl": risk.get("session_pnl"), "max_drawdown": round(self.max_dd, 2)},
                "desk": {k: fin.get(k) for k in ("desk_prints", "desk_groups", "desk_tells", "desk_views",
                                                 "desk_abstain", "desk_quiet", "sent_desk", "late", "no_quote",
                                                 "stale", "not_ready", "risk_or_quota")},
                "desk_orders_by_venue": {v: {k: n for k, n in c.items() if k.startswith("desk")}
                                         for v, c in self.dec.items()},
                "news": {"headlines": fin.get("news_in"), "dup": fin.get("news_dup"),
                         "views": fin.get("news_views"), "abstain": fin.get("news_abstain"),
                         "throttled": fin.get("news_throttled"), "sent_news": fin.get("sent_news"),
                         "decisions": dict(self.news_in),
                         "abstain_rate_pct": pct(self.news_in.get("none", 0), sum(self.news_in.values()))},
                "latency_ms": {"desk_p50": q(self.lat_desk, .5), "desk_p95": q(self.lat_desk, .95),
                               "news_p50": q(self.lat_news, .5), "news_p95": q(self.lat_news, .95)},
                "finale_loop_alive": fin.get("loop_alive"), "futures_symbols_seen": fin.get("futures"),
                "reconciliation": recon,
            },
            "ESTIMATE_not_official": {
                "desk_moments_by_venue": {v: {"moments": a, "right": b, "hit_pct": pct(b, a)}
                                          for v, (a, b) in self.desk_est.items()},
                "news_vs_60s_move": {"evaluated": self.news_est[0], "right": self.news_est[1],
                                     "no_move": self.news_est[2],
                                     "hit_pct": pct(self.news_est[1], self.news_est[0] - self.news_est[2])},
            },
        }


def render(snap: dict) -> str:
    out = [f"FINALE MONITOR (read-only) · as of {snap['as_of']} · [EXCHANGE] venue messages · [BOT] bot counters · "
           "[ESTIMATE] our reconstruction, NOT the official grade", "=" * 110]
    for sec in ("BOT", "EXCHANGE", "ESTIMATE_not_official"):
        tag = {"BOT": "[BOT]", "EXCHANGE": "[EXCHANGE]", "ESTIMATE_not_official": "[ESTIMATE]"}[sec]
        for k, v in snap[sec].items():
            out.append(f"{tag:11} {k:28} {json.dumps(v, default=str)[:300]}")
        out.append("-" * 110)
    k = snap["BOT"]["kill_switch"]
    alarms = []
    if k.get("killed"):
        alarms.append(f"KILL SWITCH ON: {k.get('reason')}")
    if any(snap["EXCHANGE"]["ARENA10_position"].values()):
        alarms.append(f"ARENA10 NOT FLAT: {snap['EXCHANGE']['ARENA10_position']}")
    if snap["BOT"]["finale_loop_alive"] is False:
        alarms.append("FINALE LOOP DEAD — restart the bot")
    if snap["EXCHANGE"]["margin_or_liquidation_events"]:
        alarms.append(f"MARGIN/LIQUIDATION EVENTS: {snap['EXCHANGE']['margin_or_liquidation_events']}")
    for v, c in snap["BOT"]["connection"].items():
        if not c.get("up"):
            alarms.append(f"VENUE DOWN: {v} (last frame {c.get('last_frame_s')} s ago)")
    out.append("ALARMS: " + (" | ".join(alarms) if alarms else "none"))
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--team", default=os.environ.get("TEAM_ID", ""), required=not os.environ.get("TEAM_ID"))
    ap.add_argument("--dir", default="sessions")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--json", help="also write the snapshot to this file")
    ap.add_argument("--every", type=float, default=2.0)
    a = ap.parse_args()
    mon = Monitor(Path(a.dir), a.team)
    while True:
        mon.poll()
        snap = mon.snapshot()
        if a.json:
            Path(a.json).write_text(json.dumps(snap, indent=1, default=str))
        if a.once:
            print(render(snap))
            return
        print("\033[2J\033[H" + render(snap), flush=True)
        time.sleep(a.every)


if __name__ == "__main__":
    main()
