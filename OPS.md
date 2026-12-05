# OPS — Team 6 Rings (Yao Zhao, Jiacheng Li, Yiran Shao, Zhuoyan Ma)

Bot: [`team/trader_w10.py`](team/trader_w10.py) (`make trader BOT=<seat>`). Method and evidence: [`docs/ops/README.md`](docs/ops/README.md).

## 1. Optimised
[`scripts/profile_hot_path.py`](scripts/profile_hot_path.py) replays the course recordings through the real bot; `on_tick` µs, median of 5 runs:

| | before (w9) mean / p50 / p99 | after (w10) |
|---|---|---|
| S7 | 19.2 / 18.1 / 26.8 | **6.5 / 4.9 / 14.6** |
| S8 | 16.8 / 15.8 / 23.2 | **6.4 / 4.8 / 13.1** |

Decisions are identical (CI-checked). Only changed books are re-read, the EWMA steps in place in numpy, and state is rebuilt only when positions change.

## 2. Instrumented
[`team/decision_log.py`](team/decision_log.py) writes buffered JSON lines: every signal (with reason), order, fill, risk block, reject and lead-lag trigger, plus a state line per second. [`scripts/monitor.py`](scripts/monitor.py) shows live health (`docs/ops/monitor.png`) and answers "what was it thinking at 14:32" (`--at`). The logs caught two bugs, both fixed and tested: an IPO allocation tripping the kill switch, and a missing `check_order` that stopped w9's trading loop.

## 3. Upgrade: multi-venue fee routing — it paid
On Nov 20 the primary charged 400 bp versus 7–15 bp on the student venues. Routed fills made **+$496 after $45 of fees**; the same notional on the primary would have cost $1,211 in fees. Shop: nothing bought (0 % quota rejects).

## 4. Sessions 7 and 8 ([`scripts/session_evidence.py`](scripts/session_evidence.py), replays in `docs/ops/`)
- **S7:** 0 % quota rejects; 8 of 8 received flashes faded within 5 s (median 0.03 s); $0 cancellation fees.
- **S8:** 6 primary and 25 secondary orders; 13 lead-lag orders, with the follower moving our way in 10 of 13 (77 %); LUNA indication sent.

## 5. LUNA and Week 3
| deal | range | priced | our bid | allocated | first day |
|---|---|---|---|---|---|
| ORCA (wk 3) | $24–28 | $28 | 100 @ $27 | 0 | +0.5 % |
| LUNA | $45–52 | $52 | 10 @ $45 | 0 | **+21 %** |

We ignored ORCA's lesson: covered deals price at the top, so our bottom-of-range bid got nothing. w10 bids at the top, sized for the pro-rata cut and capped by cash and the risk limits.

## 6. CI
516 tests and the bot imports pass: [run #36](https://github.com/WingKei67/2026Autumn-6/actions/runs/47450060764) (`docs/ops/ci.png`).
