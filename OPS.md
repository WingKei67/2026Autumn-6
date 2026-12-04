# OPS — Team 6 Rings (Yao Zhao, Jiacheng Li, Yiran Shao, Zhuoyan Ma) · seat `6_rings_trader_3`

**Code:** [`team/trader_w10.py`](team/trader_w10.py) is week 9's bot (the week-8 strategy behind the [`team/risk.py`](team/risk.py) layer) on a faster, logged path. Run it with `TEAM_ID=<seat> PYTHONPATH=engine:. python -m team.trader_w10`. Method details, honest caveats and every evidence file are in [`docs/ops/`](docs/ops/README.md).

## 1. Optimised: the decision path

Measured with [`scripts/profile_hot_path.py`](scripts/profile_hot_path.py). It replays the course recording through the real bot objects offline, on the recording's own clock, with `perf_counter_ns` around every `on_tick` and every book frame. Each version ran 5 times; the table reports the median run.

| course recording (live fee) | before (w9) `on_tick` µs, mean / p50 / p99 | after (w10) | ingest per frame, p50 |
|---|---|---|---|
| S7 Nov 13, 29,961 ticks | 19.2 / 18.1 / 26.8 | **6.5 / 4.9 / 14.6** (p50 3.7× lower) | 7.9 → 8.3 |
| S8 Nov 20, 29,998 ticks | 16.8 / 15.8 / 23.2 | **6.4 / 4.8 / 13.1** (p50 3.3× lower) | 5.2 → 5.6 |

Both versions emit **identical decisions** on every replay, and CI checks this. What changed:
- **Incremental marks.** A change set means only the books that moved are re-read, where week 7 read every book three times on every tick.
- **numpy EWMA.** The EWMA lives in preallocated numpy arrays stepped in place (`out=`, `where=`); it is bit-identical to the scalar update.
- **Positions-driven rebuilds.** Positions copy, long-only audit and P&L list are rebuilt only when positions change.
- **Idle `_quiet`.** An exact guard skips `_quiet` when it can only return None.

Honest notes: at 13 symbols numpy is *not* the win; the incremental state is. Ingest is 0.4 µs slower.

## 2. Instrumented: one JSON line per decision, one state line per second

[`team/decision_log.py`](team/decision_log.py) writes `signal` (with `why`), `order` (venue, route and fee comparison), `block` (risk reason), `fill` (fee, position, P&L), `reject`, `link`, `event` and `ipo` lines. A `state` line every second carries cash, net worth, P&L, positions, plans, flashes, quota, per-venue connectivity, kill / reduce-only state, latency p50/p99 and every mark. The trader's text logs are folded in too. The hot path only appends a dict; I/O happens off it.

[`scripts/monitor.py`](scripts/monitor.py) has three modes:
- `--follow` is the live health view; it goes red when the state line is more than 5 s old (`docs/ops/monitor.png`).
- `--at 14:32` answers "what was the bot thinking at 14:32": the last state plus every decision within ±30 s.
- `--summary` gives the session in numbers.

The sample log is `docs/ops/sample_decisions.jsonl`, from a full local week-8 run driven by [`scripts/local_session.py`](scripts/local_session.py).

**The log caught a real bug.** In that run `monitor.py --at 16:40:26` (`docs/ops/at_16-40-26.txt`) shows the sequence:
1. The bot was allocated 200 LUNA at $45.
2. 39 ms later the strategy kill switch went ON, at "P&L −$8,910".

The cause: week 7's P&L marks shares at the book mid, and an IPO has no book until it lists, so the cash outlay counted and the shares did not. The bug had been latent since week 7. A 10-share bid never moved P&L by 3 %, but a real allocation does. w10 now marks an unlisted allocation at its offer, and a regression test pins it. The screenshot keeps the pre-fix state on purpose.

**Replaying the Nov 13 tape found a worse one.** The decision log's `tick` stopped at 800 while the state lines went on. The SDK `trading_loop` calls `bot.risk.check_order()` before every order, and w9 had replaced the SDK risk object with ours, which had no such method. The first strategy signal raised an error and stopped the loop for good. Links and the IPO bid run on their own paths, so they kept going and hid the failure. No test drove the real loop, so CI missed it. The live S7/S8 bots (w7/w8) were not affected. Fixed in `e044430`, with a test that runs w9 and w10 through the SDK loop.

## 3. Upgrade: multi-venue NBBO + fee routing (built). Shop: nothing bought.

On Nov 20 the primary charged **400 bp** taker and the two student venues 15 bp and 7 bp, so 25 of our 31 orders went to the secondaries. On `feed-8773`, 32 fills ($30.3k notional) made **+$496 after $45 of fees**. The same flow on the primary would have paid **$1,211** in fees, more than the gross edge, so the router paid for itself.

It degrades safely:
- If venue discovery fails, it falls back to the fixed ports.
- A venue that is down, halted, in auction, out of tokens or SSR'd drops out of routing.
- With no venue left the order is logged `no venue` and not sent.
- Every venue order passes the risk check.

We bought nothing in the shop. Our quota rejects were 0 % in S7 and S8, so the quota upgrade fixed nothing we had. Colocation buys latency for a path that uses about 5 µs of a 100 ms tick, against a 5 s flash window where our median reaction was 0.03 s.

## 4. Sessions 7 and 8 from the recordings

Sources:
- [`scripts/session_evidence.py`](scripts/session_evidence.py) on our live tapes plus the course recordings;
- [`scripts/replay_session.py`](scripts/replay_session.py) serving those tapes to w10, with its decision log (`docs/ops/replay_*`).

| S7 | quota rejects **0.0 %** (0 of 32) · flashes: **8 of 8 received faded within 5 s, median 0.03 s** (the 9th fell in a reconnect gap) · connected **89 %** · cancellation fees **$0**: every order is an IOC, nothing rests, nothing is cancelled · window 2: nothing bought |
|---|---|
| **S8** | primary 6 + secondary 25 orders · lead-lag: **13** follower orders in the predicted direction within the lag, the follower moved our way in **10 of 11** (91 %) · LUNA indication recorded · connected **89 %** |

## 5. LUNA, and what our first listing taught us

| deal | range | priced | covered | our bid | allocated | first day |
|---|---|---|---|---|---|---|
| ORCA, Oct 23 | $24–28 | **$28** | 1.48× | 100 @ $27 | 0 | flat (+0.5 %) |
| LUNA, Nov 20 | $45–52 | **$52** | 1.77× | 10 @ $45 | 0 | **+21 %** |

We did not apply the ORCA lesson on Nov 20. Our LUNA bid sat at the bottom of the range "to meet the requirement at little risk". Covered deals here clear at the top, so a bid below the clearing price is allocated nothing, and we missed a 21 % pop.

The lesson, now coded in `trader_w10.on_ipo` (with `W10_IPO_POLICY=w8` as the fallback):
1. Bid **at the top of the range**.
2. Size for the **pro-rata cut**: 1.5–1.8× coverage leaves about 55–68 %, so we ask for `want / 0.55`, where `want` is 10 % of net worth.
3. Cap the request by cash, the seat cap and the deal, so that even a full fill fits.
4. The risk layer then checks it.

In the local week-8 run the bot asked for 250 LUNA at $52; the risk layer cut that to 200, and the exchange recorded "200 LUNA up to $52.00". Nobody else bid in that run, so the deal priced at $45 and we were allocated all 200 shares. This is the undersubscribed case, and the caps held.

## 6. CI

`pytest tests/ -q` passes 512 tests, and `import arena, trader.trader, broker.broker, exchange.server, team.config` is clean. The green GitHub Actions run is in `docs/ops/ci.png` (run #33, commit `3604605`); every later push runs the same checks: <https://github.com/WingKei67/2026Autumn-6/actions?query=branch%3Ayiran-week2>.
