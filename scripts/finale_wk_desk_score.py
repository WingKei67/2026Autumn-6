"""Yao Zhao, written live on Dec 6 (read-only) and kept as evidence. FINALE_SESSIONS=<dir> FINALE_TEAM=<seat>.
READ-ONLY cumulative Part A estimate across ALL production processes of the seat (old + restored), de-duplicated.

Desk: a qualifying moment = one house-desk working order (a run of the desk's non-tell prints, group >= 9 shares)
      that follows at least one of OUR desk orders on the same venue/symbol within (0.3 s, 5 s]. Several of our
      orders before the same desk working order count ONCE (side = our first order's side).
News: a reaction = one unique headline (venue, headline text) that we classified directional AND for which an
      order of ours on that venue/symbol/side was ACKed by the exchange within 2 s of our send.
Everything here is an ESTIMATE of the unpublished scorer.
"""
import glob
import os
import json
import re
import time
from collections import Counter, defaultdict

SESS = os.environ.get("FINALE_SESSIONS", "sessions")
TEAM = os.environ.get("FINALE_TEAM", "6_rings_trader_1")
now = time.time()

# decisions of every process, tagged with the process stamp
dec = []
for f in sorted(glob.glob(f"{SESS}/decisions_{TEAM}_*.jsonl")):
    stamp = re.search(r"_(\d{8}_\d{6})\.jsonl$", f).group(1)
    for line in open(f):
        if '"finale"' not in line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        r["_p"] = stamp
        dec.append(r)

acks, mids, desk = defaultdict(list), defaultdict(list), defaultdict(list)
for f in sorted(glob.glob(f"{SESS}/live_{TEAM}_*.jsonl")):
    name = f.rsplit("/", 1)[1][len(f"live_{TEAM}_"):-6]
    v = "primary" if name.split("_")[0].isdigit() else name.split("_")[0]
    for line in open(f):
        if '"order_ack"' in line:
            r = json.loads(line); m = r["msg"]
            acks[v].append((r["ts"], m.get("symbol"), m.get("side")))
        elif "house_desk" in line and "trade_execution" in line:
            r = json.loads(line); m = r["msg"]
            desk[(v, m["symbol"])].append((r["ts"], 1 if m["buyer_id"] == "house_desk" else -1, m["quantity"]))
        elif '"book_snapshot"' in line:
            r = json.loads(line); m = r["msg"]
            if m["bids"] and m["asks"]:
                mids[(v, m["symbol"])].append((r["ts"], (m["bids"][0][0] + m["asks"][0][0]) / 2))
for L in list(mids.values()) + list(acks.values()):
    L.sort()


def mid_at(v, s, t):
    best = None
    for ts, m in mids.get((v, s), []):
        if ts <= t:
            best = m
        else:
            break
    return best


# ── news ─────────────────────────────────────────────────────────────────
ni = [r for r in dec if r.get("what") == "news_in"]
na = [r for r in dec if r.get("what") == "news"]
seen, rows, cnt = set(), [], Counter()
for r in sorted(ni, key=lambda x: x["ts"]):
    v, s, d = r["venue"], r.get("symbol"), r.get("decision")
    key = (v, (r.get("headline") or "").strip().lower())
    if key in seen:
        continue
    seen.add(key)
    a = [x for x in na if x["_p"] == r["_p"] and x["venue"] == v and str(x.get("id")) == str(r.get("id"))]
    sent = [x for x in a if x.get("sent")]
    side = a[0]["side"] if a else d
    acked = any(sym == s and sd == x["side"] and 0 <= t - x["ts"] < 2.0 for x in sent for t, sym, sd in acks[v])
    m0 = mid_at(v, s, r["ts"]); m1 = mid_at(v, s, r["ts"] + 60) if now > r["ts"] + 60 else None
    move = (m1 / m0 - 1) if (m0 and m1) else None
    ok = None if (d == "none" or move is None or abs(move) < 5e-4) else ((move > 0) == (d == "buy"))
    for sc in ["all"] + (["primary"] if v == "primary" else []):
        cnt[(sc, "headlines")] += 1
        if d == "none":
            cnt[(sc, "neutral")] += 1
            continue
        cnt[(sc, "directional")] += 1
        cnt[(sc, "reacted")] += acked
        if acked and ok is not None:
            cnt[(sc, "r_meas")] += 1; cnt[(sc, "r_right")] += int(ok)
        if ok is not None:
            cnt[(sc, "meas")] += 1; cnt[(sc, "right")] += int(ok)
    rows.append((r["t"][:8], r["_p"][-6:], v, s, d, bool(sent), acked, move, ok, (r.get("headline") or "")[:46]))
print("recent headlines (time proc venue sym decision sent ACKed 60s-move ok):")
for t, p, v, s, d, sent, acked, move, ok, h in rows[-8:]:
    print(f"  {t} {p} {v:9} {s:5} {d:4} {str(sent):5} {str(acked):5} {'' if move is None else f'{1e4*move:+5.0f}bp':8} "
          f"{'' if ok is None else ok!s:5} {h}")
for sc in ("primary", "all"):
    g = lambda k: cnt[(sc, k)]
    print(f"[news {sc}] unique headlines {g('headlines')} | directional {g('directional')} | neutral {g('neutral')} "
          f"(we trade none) | REACTIONS (ACKed) {g('reacted')} — of those measurable {g('r_meas')}, right {g('r_right')} | "
          f"all directional calls measurable {g('meas')}, right {g('right')}")

# ── desk ─────────────────────────────────────────────────────────────────
def groups(L):
    out = []
    for t, sd, q in sorted(L):
        if out and t - out[-1][0] <= 0.15 and out[-1][1] == sd:
            out[-1][2] += q
        else:
            out.append([t, sd, q])
    return out


G = {k: [g for g in groups(L) if g[2] >= 9] for k, L in desk.items()}
moments = {}                                   # (venue, symbol, desk group ts) -> (our first side, desk side)
orders = Counter()
for r in sorted((x for x in dec if x.get("what") == "desk" and x.get("sent")), key=lambda x: x["ts"]):
    if r["ts"] + 5 > now:
        continue
    v, s = r["venue"], r["symbol"]
    orders[v] += 1
    nxt = [g for g in G.get((v, s), []) if r["ts"] + 0.3 < g[0] <= r["ts"] + 5.0]
    if nxt:
        g = nxt[0]
        moments.setdefault((v, s, g[0]), (r["side"], "buy" if g[1] > 0 else "sell"))
for sc in ("primary", "all"):
    ms = [(k, x) for k, x in moments.items() if sc == "all" or k[0] == "primary"]
    right = sum(1 for _, (ours, theirs) in ms if ours == theirs)
    o = sum(n for v, n in orders.items() if sc == "all" or v == "primary")
    print(f"[desk {sc}] our desk orders {o} | UNIQUE desk working orders we preceded {len(ms)} | our side right {right}"
          + (f" ({100 * right / len(ms):.0f}%)" if ms else ""))
