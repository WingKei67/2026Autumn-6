# OPS — Team 6 Rings (Yao Zhao, Jiacheng Li, Yiran Shao, Zhuoyan Ma) · seat `6_rings_trader_3`

**Bot:** [`team/trader_w10.py`](team/trader_w10.py) — week 9's bot (week-8 strategy + [`team/risk.py`](team/risk.py)) on a faster, logged path. `make trader BOT=<seat>` runs it. Method, caveats and every evidence file: [`docs/ops/README.md`](docs/ops/README.md).

## 1. Optimised: the decision path
[`scripts/profile_hot_path.py`](scripts/profile_hot_path.py) replays the course recording through the real bot objects on the recording's clock, timing every `on_tick` and book frame (5 runs, median reported).

| recording | before (w9) `on_tick` µs mean / p50 / p99 | after (w10) | ingest p50 µs |
|---|---|---|---|
| S7 Nov 13, 29,961 ticks | 19.2 / 18.1 / 26.8 | **6.5 / 4.9 / 14.6** (p50 3.7× lower) | 7.9 → 8.3 |
| S8 Nov 20, 29,998 ticks | 16.8 / 15.8 / 23.2 | **6.4 / 4.8 / 13.1** (p50 3.3× lower) | 5.2 → 5.6 |

Decisions are **identical** before and after (checked in CI). Changes: only books that moved are re-read (week 7 read all of them 3× a tick); EWMA in preallocated numpy arrays, bit-identical; positions-driven state rebuilt only when positions change; an exact guard skips `_quiet` when it can only return None. At 13 symbols the incremental state, not numpy, is the win; ingest is 0.4 µs slower.

## 2. Instrumented: a JSON line per decision, a state line per second
[`team/decision_log.py`](team/decision_log.py) logs `signal` (with why), `order` (venue, route, fee comparison), `block` (risk reason), `fill` (fee, position, P&L), `reject`, `link`, `ipo`, `event`, plus a per-second `state` line (cash, P&L, positions, quota, venue health, kill state, latency, marks). Logging is buffered: the per-second state task flushes it, with an early flush at 500 records. [`scripts/monitor.py`](scripts/monitor.py): `--follow` (live health, red when state is >5 s old; `docs/ops/monitor.png`), `--at 14:32` (what the bot was thinking then), `--summary`. Sample: `docs/ops/sample_decisions.jsonl`.

The logs found two bugs, both fixed with regression tests: (1) an IPO allocation, unmarked until listing, tripped the kill switch (`docs/ops/at_16-40-26.txt`); (2) w9's risk object lacked the SDK's `check_order`, so the first strategy signal ended the trading loop (`e044430`; the live w7/w8 bots were not affected).

## 3. Upgrade: multi-venue NBBO + fee routing — it paid
On Nov 20 the primary charged 400 bp taker vs 15 / 7 bp on the student venues; 25 of 31 orders went there. On `feed-8773`, 32 fills ($30.3k) made **+$496 after $45 of fees**; the same notional at the primary's fee would have cost $1,211 — **≈ $1,166 saved** (a fee counterfactual; it assumes the same fills and prices). Falls back to fixed ports if discovery fails; unhealthy venues drop out; every venue order passes the risk check. **Shop: nothing bought** — quota rejects were 0 %, and the decision path uses ~5 µs of a 100 ms tick.

## 4. Sessions 7 and 8 (live tapes + course recordings; [`scripts/session_evidence.py`](scripts/session_evidence.py), [`scripts/replay_session.py`](scripts/replay_session.py))
| S7 | quota rejects **0.0 %** · flashes **8 of 8 received faded within 5 s**, median 0.03 s · connected 89 % · cancellation fees $0 (IOC only) |
|---|---|
| **S8** | primary 6 + secondary 25 orders · **13** lead-lag follower orders within the lag; follower then moved our way in **10 of 13 (76.9 %)**, or 10 of 11 non-flat (90.9 %) — our reconstruction, not the grader's metric · LUNA indication recorded · connected 89 % |

Replays of both tapes with w10 connected (after the fix): `docs/ops/replay_s7.txt`, `replay_s8.txt` (primary only).

## 5. LUNA, and Week 3's lesson
| deal | range | priced | covered | our bid | allocated | first day |
|---|---|---|---|---|---|---|
| ORCA (wk 3), Oct 23 | $24–28 | $28 | 1.48× | 100 @ $27 | 0 | +0.5 % |
| LUNA, Nov 20 | $45–52 | $52 | 1.77× | 10 @ $45 | 0 | **+21 %** |

We did not apply the ORCA lesson: covered deals clear at the top, so our bottom-of-range bid got nothing and missed a 21 % pop. w10 now bids **at the top of the range**, sized for the pro-rata cut (10 % of net worth ÷ 0.55), capped by cash, seat cap and deal, then risk-checked.

## 6. CI
`pytest tests/ -q` (516 tests) and the import check (`arena`, `team.trader`, `team.trader_w10`) are green: run #36 on `d319ff4`, <https://github.com/WingKei67/2026Autumn-6/actions/runs/47450060764> (screenshot `docs/ops/ci.png`); every later push on `yiran-phase4` runs the same checks: <https://github.com/WingKei67/2026Autumn-6/actions?query=branch%3Ayiran-phase4>.
