#!/usr/bin/env python
"""Finale news: did the price follow each directional headline's tone?

For every NEWS headline on our three venues (primary from the course recording,
the two secondaries from our own feed tapes) that team.finale_news scores
|s| >= 0.5, compare the venue's price at the headline with its price 30, 60
and 90 s later, by mid and by ref_price. Flat moves are reported both ways.

    PYTHONPATH=engine:. python scripts/s9_news_follow.py \
        <session_week10_20261206_171016_market.jsonl.gz> \
        sessions/live_6_rings_trader_3_feed-87*_20261206_1[1-4]*.jsonl
"""
import gzip, json, re, sys, bisect
from collections import defaultdict
from team.finale_news import NewsModel
market, feeds = sys.argv[1], sys.argv[2:]
T0 = T1 = None
px = defaultdict(lambda: defaultdict(list))
news = {}
def take(v, ts, m):
    t = m.get('type')
    if t == 'book_snapshot':
        b, a = m.get('bids') or [], m.get('asks') or []
        mid = (b[0][0] + a[0][0]) / 2 if b and a else None
        px[v][m['symbol']].append((ts, mid, m.get('ref_price')))
    elif t == 'session_event' and m.get('event') == 'NEWS':
        d = m.get('data') or {}
        news[(v, d.get('id'))] = (ts, d.get('symbol'), d.get('headline', ''))
with gzip.open(market, 'rt') as f:
    for l in f:
        d = json.loads(l); ts = d['ts']; T0 = T0 or ts; T1 = ts
        take('primary', ts, d['msg'])
for p in feeds:
    v = re.search(r'_(feed-\d+)_', p).group(1)
    for l in open(p):
        if '"book_snapshot"' not in l and '"NEWS"' not in l: continue
        try: d = json.loads(l)
        except ValueError: continue
        if d.get('out'): continue
        if T0 <= d['ts'] <= T1: take(v, d['ts'], d['msg'])
keys = {}
for v in px:
    for s in px[v]:
        px[v][s].sort(key=lambda x: x[0]); keys[(v, s)] = [x[0] for x in px[v][s]]
def at(v, s, t, k):
    ser = px[v].get(s, []); i = bisect.bisect_right(keys.get((v, s), []), t) - 1
    while i >= 0 and ser[i][k] is None: i -= 1
    return ser[i][k] if i >= 0 else None
model = NewsModel(); rows = []; ndir = 0
for (v, nid), (ts, sym, h) in news.items():
    s = model.score(h, sym)[0]
    tone = (s > 0) - (s < 0) if abs(s) >= 0.5 else 0
    if not tone: continue
    ndir += 1
    for k, kn in ((1, 'mid'), (2, 'ref')):
        p0 = at(v, sym, ts, k)
        for hs in (30, 60, 90):
            p1 = at(v, sym, ts + hs, k)
            if p0 and p1: rows.append((v, kn, hs, (p1 > p0) - (p1 < p0), tone))
print(f"headlines {len(news)} ({ {v: sum(1 for x in news if x[0]==v) for v in px} }), directional {ndir}")
for kn in ('mid', 'ref'):
    for scope in ('primary', 'all venues'):
        out = []
        for hs in (30, 60, 90):
            r = [x for x in rows if x[1] == kn and x[2] == hs and (scope == 'all venues' or x[0] == 'primary')]
            right = sum(1 for x in r if x[3] == x[4]); flat = sum(1 for x in r if x[3] == 0); nf = len(r) - flat
            out.append(f"{hs}s {right}/{nf}={100*right/max(1,nf):.0f}% (flat wrong {100*right/max(1,len(r)):.0f}%)")
        print(f"{kn} · {scope:10} · " + " | ".join(out))
