"""Yao Zhao, written live on Dec 6 (read-only) and kept as evidence. FINALE_SESSIONS=<dir> FINALE_TEAM=<seat>.
READ-ONLY cumulative News scoring estimate over every production process of the seat and all three venue tapes."""
import glob
import os, json, math, re, time
from collections import Counter, defaultdict
from datetime import datetime
SESS = os.environ.get("FINALE_SESSIONS", "sessions"); T = os.environ.get("FINALE_TEAM", "6_rings_trader_1")
now = time.time(); CLOSE = datetime(2026, 12, 6, 14, 0).timestamp(); RESUME = datetime(2026, 12, 6, 12, 26, 48).timestamp()
dec = []
for f in sorted(glob.glob(f"{SESS}/decisions_{T}_*.jsonl")):
    p = re.search(r"_(\d{8}_\d{6})\.jsonl$", f).group(1)
    for l in open(f):
        if '"finale"' in l:
            try: r = json.loads(l)
            except json.JSONDecodeError: continue
            r["_p"] = p; dec.append(r)
outs, acks, mids = defaultdict(list), defaultdict(list), defaultdict(list)
for f in sorted(glob.glob(f"{SESS}/live_{T}_*.jsonl")):
    name = f.rsplit("/", 1)[1][len(f"live_{T}_"):-6]
    v = "primary" if name.split("_")[0].isdigit() else name.split("_")[0]
    for l in open(f):
        if '"place_order"' in l:
            r = json.loads(l); m = r["msg"]; outs[(v, m["symbol"])].append((r["ts"], m["side"], int(m["quantity"])))
        elif '"order_ack"' in l:
            r = json.loads(l); m = r["msg"]; acks[v].append((r["ts"], m.get("symbol"), m.get("side")))
        elif '"book_snapshot"' in l:
            r = json.loads(l); m = r["msg"]
            if m["bids"] and m["asks"]: mids[(v, m["symbol"])].append((r["ts"], (m["bids"][0][0] + m["asks"][0][0]) / 2))
def mid_at(v, s, t):
    b = None
    for ts, m in mids.get((v, s), []):
        if ts <= t: b = m
        else: break
    return b
ni = sorted((r for r in dec if r.get("what") == "news_in"), key=lambda r: r["ts"])
na = [r for r in dec if r.get("what") == "news"]
seen = set(); rows = []
for r in ni:
    v, s, d = r["venue"], r.get("symbol"), r.get("decision")
    key = (v, (r.get("headline") or "").strip().lower())
    if key in seen: continue
    seen.add(key)
    sent = [x for x in na if x["_p"] == r["_p"] and x["venue"] == v and str(x.get("id")) == str(r.get("id")) and x.get("sent")]
    acked = any(sym == s and sd == x["side"] and 0 <= t - x["ts"] < 2 for x in sent for t, sym, sd in acks[v])
    win = [(t, sd, q) for t, sd, q in outs.get((v, s), []) if r["ts"] <= t <= r["ts"] + 60]
    net = sum(q if sd == "buy" else -q for t, sd, q in win)
    m0 = mid_at(v, s, r["ts"]); m1 = mid_at(v, s, r["ts"] + 60) if now > r["ts"] + 60 else None
    mv = (m1 / m0 - 1) if (m0 and m1) else None
    rows.append(dict(t=r["t"][:8], ts=r["ts"], v=v, s=s, d=d, acked=acked, net=net, n_win=len(win), mv=mv, h=(r.get("headline") or "")[:44]))
def verdict(x):
    if x["mv"] is None: return "pending"
    if abs(x["mv"]) < 5e-4: return "flat"
    side = 1 if x["net"] > 0 else -1 if x["net"] < 0 else 0
    return "right" if side and (x["mv"] > 0) == (side > 0) else "wrong"
def mvs(x):
    return "" if x["mv"] is None else "%+5.0fbp" % (1e4 * x["mv"])
re_ = [x for x in rows if x["d"] != "none" and x["acked"]]
print("REACTED headlines (ACKed news order), net = ALL our orders on that venue/symbol in [headline, +60 s]:")
for x in re_:
    print(f"  {x['t']} {x['v']:9} {x['s']:5} view {x['d']:4} net {x['net']:+3d} ({x['n_win']} orders) "
          f"move {mvs(x):8} {verdict(x):7} {x['h']}")
for sc in ("primary", "all"):
    R = [x for x in re_ if sc == "all" or x["v"] == "primary"]
    c = Counter(verdict(x) for x in R)
    byv = {v: dict(Counter(verdict(x) for x in R if x["v"] == v)) for v in sorted({x["v"] for x in R})}
    need_n = max(0, 20 - len(R))
    print(f"[{sc}] reactions {len(R)} | right {c['right']} wrong {c['wrong']} flat(<5bp) {c['flat']} pending {c['pending']} | by venue {byv}")
    tot_final = max(20, len(R))
    print(f"   to reach >=20 at >=65%: {need_n} more reactions; correct needed in total {math.ceil(0.65 * tot_final)} "
          f"(have {c['right']}; i.e. {max(0, math.ceil(0.65 * tot_final) - c['right'])} more right; flat/pending count as not-right here)")
    post = [x for x in R if x["ts"] >= RESUME]
    rate = len(post) / max(1e-9, (now - RESUME) / 60)
    print(f"   post-hotfix rate {len(post)} in {(now - RESUME)/60:.0f} min = {rate:.2f}/min -> expected at 14:00: {len(R) + rate * max(0, (CLOSE - now) / 60):.0f}")
neu = [x for x in rows if x["d"] == "none"]
for sc in ("primary", "all"):
    N = [x for x in neu if sc == "all" or x["v"] == "primary"]
    print(f"[{sc}] neutral headlines {len(N)}, with ANY order of ours on that venue/symbol within 60 s: {sum(1 for x in N if x['n_win'])}")
dirs = [x for x in rows if x["d"] != "none"]
print(f"directional headlines: primary {sum(x['v']=='primary' for x in dirs)}, all {len(dirs)}; not reacted: {len(dirs) - len(re_)}")
