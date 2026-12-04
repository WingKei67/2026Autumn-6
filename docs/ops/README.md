# docs/ops — the evidence behind OPS.md

| file | what | regenerate with |
|---|---|---|
| `profile_tables.md` | before/after timing, S7, S8 and a synthetic day; the decision-equality check | `scripts/profile_hot_path.py` (commands inside) |
| `s7_w9_vs_w10.json`, `s8_w9_vs_w10.json` | the same rows, machine-readable | `... --json <file>` |
| `s7_partA.txt`, `s8_partA.txt` | the Part A checks computed from our live tapes + the course recordings | `scripts/session_evidence.py s7 / s8` |
| `replay_s7.txt`, `replay_s8.txt` | `scripts/replay_session.py` serving our live tape, w10 connected to it: its decision log, summarised | `scripts/monitor.py <decisions file> --summary / --at` |
| `sample_decisions.jsonl` | an excerpt of the structured log of a full local week-8 run | `scripts/local_session.py` (exchange + bot + driver) |
| `at_16-40-26.txt` | `monitor.py --at`: the IPO allocation and the kill switch it tripped (the bug w10 fixes) | `scripts/monitor.py <file> --at 16:40:26 --window 3` |
| `monitor.png` | the health view at the end of that run | `scripts/monitor.py <file> --svg monitor.svg` |
| `ci.png` | the green GitHub Actions run #36 (commit `d319ff4`, branch `yiran-phase4`) | — |

## Profiling method, in full

`scripts/profile_hot_path.py` replays a course market recording (`session_week0N_*_market.jsonl.gz`)
through the real `Week9Trader`/`W9Bot` and `Week10Trader`/`W10Bot` objects, offline, with a fake socket.

The replay is set up like this:
- Book snapshots, trades and session events are dispatched exactly as `W7Bot.listen` dispatches them.
- `on_tick` runs once per 0.1 s of recorded time, the SDK `trading_loop` cadence.
- The trader modules' `time.monotonic` is replaced by the recording's clock, so token buckets, cooldowns and risk windows run at session pace and not at replay speed.
- The live seat learned its taker fee from a `FEE_SCHEDULE` event that the market recording does not carry, so `--taker` injects it (S7 200 bp, S8 400 bp).

It measures two paths:
- **decide**: `time.perf_counter_ns()` around each `owner.on_tick(market, portfolio)` call.
- **ingest**: the same timer around each book frame (`WIRE.validate_json`, then `update_book`, the risk layer's `on_quote` and the lead-lag detector).

Orders the strategy emits go through the real `_place_order` (risk check and fake send), which is not timed.

Every configuration is replayed 5 times and the run with the median total is reported (Python 3.11.17, Apple M5, GC on, nothing else in the loop). `--cprofile` gives the hotspot list that drove each change:
- In w9, `_decide` and `_check_long_only` dominated, plus 926k `_ok` calls and 413k `best_bid` calls per session.
- Once the token bucket stopped starving the replay, w9's `_quiet` took two-thirds of the remaining time.

## Honest notes

- The decisions are identical: both versions emit the same `(tick, symbol, side, qty, price)` list on every replay. `tests/test_trader_w10.py` checks this in CI on a synthetic day with flashes, event plans and a halt, at two fee levels. It also checks that the numpy EWMA equals week 7's scalar update exactly (`==`, not approx).
- The numpy step is not where the speedup comes from at 13 symbols. A microbenchmark of the EWMA step alone gives 1.25 µs for numpy against 0.79 µs for a dict loop at 13 symbols, 1.27 against 3.46 µs at 64 and 1.74 against 27 µs at 500. The speedup comes from not re-reading unchanged books and not rebuilding unchanged state.
- Ingest got about 0.4 µs slower per frame, which is the price of the change set.
- Offline numbers compare versions; they are not wall-clock latency. Live, on a laptop that also runs the exchange, the bot's own `LATENCY` line reports an `on_tick` p50 of about 150–190 µs. Caches are cold after a 0.1 s sleep. That is still under 0.2 % of the 100 ms tick.
- `_quiet_idle()` skips `tradeable()`, whose only side effect is to drop a halt whose deadline has passed. The next call anywhere does the same, so no answer changes.

## The lead-lag check, in full

`session_evidence.py s8` re-runs the live `LinkDetector` on the leader marks (`ref_price`) in our primary tape, with the same links, thresholds and warm-up. It then pairs each trigger with an order of ours on the follower, in the trigger's direction, sent before the lag ran out, on any venue.

"Right direction" means the follower's mid on the primary moved our way over the next `lag` seconds. Orders where it did not move are excluded from the denominator.

This is a reconstruction. The Nov 20 bot printed its `LINK` lines to the terminal, and only the tapes were kept, which is the gap the decision log now closes.

## Detail moved out of OPS.md (to keep it to one page)

### The two bugs the logs and replays found
- **IPO allocation tripped the kill switch.** In the local week-8 run, `monitor.py --at 16:40:26` (`at_16-40-26.txt`) shows the bot allocated 200 LUNA at $45, then 39 ms later the strategy kill switch ON at "P&L −$8,910". Week 7's P&L marks shares at the book mid, and an IPO has no book until it lists, so the cash outlay counted and the shares did not. A 10-share bid never moved P&L by 3 %; a real allocation does. w10 marks an unlisted allocation at its offer price (`test_unlisted_ipo_allocation_does_not_trip_the_kill_switch`). `monitor.png` keeps the pre-fix state on purpose.
- **w9's trading loop died on the first signal.** Replaying the Nov 13 tape, the decision log's `tick` stopped at 800 while state lines continued. The SDK `trading_loop` calls `bot.risk.check_order()` before every order; w9 had replaced the SDK risk object with ours, which had no such method, so the first strategy signal raised and the loop ended. Links and the IPO bid run on their own paths, which hid it, and no test drove the real loop. Fixed in `e044430` (`RiskManager.check_order` approves; the real check stays in `_place_order`), with `test_signals_survive_the_sdk_trading_loop[w9, w10]`. The live S7/S8 bots (w7/w8) did not use this risk layer.

### Routing: how it degrades
- Venue discovery fails → the fixed ports.
- A venue that is down, halted, in auction, out of tokens or under SSR drops out of routing.
- No venue left → the order is logged `no venue` and not sent.
- Every venue order passes `RiskManager.check()`.

### Fee counterfactual
| | fees |
|---|---|
| actual, `feed-8773` (32 fills, $30.3k notional) | $45 |
| the same notional at the primary's 400 bp taker | $1,211 |
| estimated saving | **$1,166** |

This assumes the same fills at the same prices; the primary's book might not have filled the same quantities there.

### Why nothing was bought in the shop
Quota rejects were 0 % in both S7 and S8, so the quota upgrade fixes nothing we had. Colocation buys latency for a path that takes about 5 µs of a 100 ms tick, against a 5 s flash window where our median reaction was 0.03 s.

### LUNA in the local run
The bot asked for 250 LUNA at $52; the risk layer cut that to 200 (max position), and the exchange recorded "200 LUNA up to $52.00". Nobody else bid in that run, so the deal priced at $45 and we got all 200: the undersubscribed case, with the caps holding. `W10_IPO_POLICY=w8` restores the old bottom-of-range bid.

### Lead-lag accuracy, both ways
Of the 13 follower orders matched to a trigger, the follower's mid moved our way over the lag for 10, against us for 1, and not at all for 2. Counting flat as wrong: 10/13 = 76.9 %. Excluding flat: 10/11 = 90.9 %. Both are our reconstruction of "right direction" from the tape; the grader's own metric may differ.
