"""Week 8: find the three hidden lead-lag links in the week-8 history.

    python -I scripts/week08_find_links.py "/Users/.../week08_history"

Pipeline (fast because nothing row-by-row touches Python):
  1. DuckDB scans only (session, tick, symbol, mark) from the Parquet files.
  2. numpy fills a dense array marks[session, tick, symbol] (1000 x 2400 x 12).
  3. One-tick log returns; scheduled-event windows, halts and the open are masked.
  4. For every (leader, follower, lag) the pooled correlation and beta
     beta = cov(r_lead[t], r_foll[t+lag]) / var(r_lead) -- the echo fraction.
  5. For the top links: a "big move" test that mirrors the grading rule --
     after a leader move above a threshold, does the follower move in the
     predicted direction over the next lag+1 ticks?
"""
import sys
import time

import duckdb
import numpy as np

root = sys.argv[1] if len(sys.argv) > 1 else "week08_history"
t0 = time.perf_counter()
con = duckdb.connect()
syms = [s for (s,) in con.execute(
    f"SELECT DISTINCT symbol FROM read_parquet('{root}/books/*/*.parquet', hive_partitioning=1) ORDER BY 1"
).fetchall()]
code = {s: i for i, s in enumerate(syms)}
d = con.execute(f"""
    SELECT session::INT AS session, tick, symbol, mark
    FROM read_parquet('{root}/books/*/*.parquet', hive_partitioning=1)
""").fetchnumpy()
NS = int(d["session"].max()) + 1
NT = int(d["tick"].max()) + 1
sc = np.searchsorted(np.array(syms), d["symbol"].astype(str))
marks = np.full((NS, NT, len(syms)), np.nan)
marks[d["session"], d["tick"], sc] = d["mark"]
t_load = time.perf_counter() - t0

with np.errstate(divide="ignore", invalid="ignore"):
    r = np.diff(np.log(marks), axis=1)            # r[:, t] = return from tick t to t+1
r[~np.isfinite(r)] = np.nan

# Mask: the open, the three scheduled events with their halts, LUNA's listing.
mask = np.ones(NT - 1, bool)
for lo, hi in ((0, 40), (280, 400), (530, 580), (680, 800), (980, 1040)):
    mask[lo:hi] = False
r[:, ~mask, :] = np.nan

# ARENA10 is an index, LUNA an IPO: both left out of the candidates.
stocks = [s for s in syms if s not in ("ARENA10", "LUNA")]
si = [code[s] for s in stocks]
rs = r[:, :, si]

MAXLAG = 10
res = []
for i, a in enumerate(stocks):
    x_all = rs[:, :, i]
    for j, b in enumerate(stocks):
        if i == j:
            continue
        y_all = rs[:, :, j]
        for L in range(0, MAXLAG + 1):
            x = x_all[:, : x_all.shape[1] - L]
            y = y_all[:, L:]
            ok = np.isfinite(x) & np.isfinite(y)
            xv, yv = x[ok], y[ok]
            xv = xv - xv.mean(); yv = yv - yv.mean()
            c = (xv @ yv) / np.sqrt((xv @ xv) * (yv @ yv))
            beta = (xv @ yv) / (xv @ xv)
            res.append((abs(c), c, beta, a, b, L, ok.sum()))
res.sort(reverse=True)
t_scan = time.perf_counter() - t0 - t_load

print(f"loaded {len(d['mark']):,} rows, {NS} sessions x {NT} ticks x {len(syms)} symbols in {t_load:.1f} s; "
      f"scan of {len(res)} candidates in {t_scan:.1f} s")
print("\nTop 15 (leader -> follower, lag): corr, beta (echo fraction)")
for _, c, beta, a, b, L, n in res[:15]:
    print(f"  {a:>5} -> {b:<5} lag {L:2d}: corr {c:+.4f}  beta {beta:+.3f}  n={n:,}")
noise = np.array([x[0] for x in res[30:]])
print(f"\nbackground |corr|: median {np.median(noise):.4f}, 99th pct {np.percentile(noise, 99):.4f}")

# Distinct links: best lag per (leader, follower), skip reverse/duplicate pairs.
links, seen = [], set()
for _, c, beta, a, b, L, n in res:
    if (a, b) in seen or (b, a) in seen:
        continue
    seen.add((a, b))
    if len({a, b} & {s for l in links for s in l[:2]}):
        continue
    links.append((a, b, L, np.sign(c), beta, c))
    if len(links) == 3:
        break

print("\nThe three links + the big-move test (graded rule: >=60% right direction)")
for a, b, L, sgn, beta, c in links:
    x = rs[:, :, stocks.index(a)]
    y = rs[:, :, stocks.index(b)]
    sd = np.nanstd(x)
    print(f"  {a} -> {b}  lag {L}  {'SAME' if sgn > 0 else 'OPPOSITE'}  beta {beta:+.3f}  corr {c:+.4f}  "
          f"leader 1-tick sd {sd*1e4:.1f} bp")
    for k in (2.0, 3.0, 4.0):
        hits = tot = 0
        gains = []
        T = x.shape[1]
        for s in range(x.shape[0]):
            big = np.where(np.abs(x[s]) > k * sd)[0]
            big = big[big + L + 1 < T]
            for t in big:
                # we see the move at tick t+1, order then; echo lands at t+L -> follower ret over (t+1 .. t+L+1]
                fy = np.nansum(y[s, t + 1: t + L + 1])
                if fy == 0 or not np.isfinite(fy):
                    continue
                pred = sgn * np.sign(x[s, t])
                tot += 1
                hits += np.sign(fy) == pred
                gains.append(pred * fy)
        if tot:
            print(f"     |move|>{k:.0f}sd: {tot:6d} signals ({tot/x.shape[0]:.1f}/session), "
                  f"hit {hits/tot:.1%}, mean follower gain {np.mean(gains)*1e4:+.1f} bp")
print(f"\ntotal {time.perf_counter() - t0:.1f} s")
