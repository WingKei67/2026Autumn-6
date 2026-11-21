# RISK_EVIDENCE.md — every guard fires (Team 6 Rings, Phase 3)

**Team:** Yao Zhao, Zhuoyan Ma, Jiacheng Li, Yiran Shao

Each guard is backed by up to three kinds of evidence:
- **(a)** unit tests;
- **(b)** annotated lines from a local stress session;
- **(c)** for Session 6, the recording.

**Test counts:**
- Risk and broker tests: **59 passed** (`evidence/pytest_phase3_risk.txt`).
- Whole suite: **323 passed** on our machine (`evidence/pytest_full_suite.txt`). Two network smoke tests skip where the arena (`.env`) or `yfinance` is unavailable: a clean checkout of this branch without `.env` gives 322 passed, 1 skipped.

```
python -m pytest tests/test_risk_*.py tests/test_week6_broker.py -v
python scripts/run_phase3_stress.py                        # → evidence/phase3_stress*.txt|log
python week6/event_rider_backtest.py <tapes> --no-risk      # A/B → evidence/risk_backtest_ab.txt
python scripts/session_evidence.py sessions/session_week06_20261106_214023_market.jsonl \
    evidence/live_logs/6_rings_trader_4_20261106_152703.log evidence/live_logs/6_rings_trader_4_20261106_155412.log \
    --seat 6_rings_trader_4 --seat-cap 300 --utc-offset -6 --via-replay
```

**Inputs.** Our Session 6 live logs are in `evidence/live_logs/`. The recordings (`sessions/*.jsonl`) are the course's session recordings; `sessions/` is not committed (the week-2 recording alone is 265 MB), so place them there to rerun the Session 6 evidence and the A/B backtest.

**The stress session** (`scripts/run_phase3_stress.py`) is a local, accelerated run on the real exchange engine with the week-6 scenario. It is not a Friday recording. The bot connects over a real WebSocket, with `SEAT_POSITION_CAP=300` as in the Session 6 live run (the code default is 150). The run injects, in order:
1. a halt on INTC mid-ride;
2. a market-wide flash crash;
3. a manual `flatten` while INTC is halted again;
4. `off` 60 ticks later;
5. a dropped socket;
6. the teacher lifting every circuit breaker.

Times in the bot are venue ticks.

## 1. Hard limits, checked before an order is emitted

**(a) Tests.**

| What it shows | Test |
|---|---|
| Position cap, both sides | `test_position_limit_clips_an_order_to_what_fits`, `test_short_side_has_the_same_cap` |
| In-flight orders count | `test_orders_in_flight_count_toward_the_limit` |
| Gross and net limits | `test_gross_notional_limit`, `test_net_notional_limit` |
| Price collar and order notional | `test_price_collar_blocks_a_fat_finger_price`, `test_one_order_notional_cap` |
| Through the real send path: nothing reaches the wire at the cap; below it, only what fits | `test_breaching_order_never_reaches_the_wire` |
| `signals()` clips before emitting | `test_strategy_signals_are_checked_before_they_are_emitted` |
| **Account limits on every order**: buying back a strategy short is limited when the account is long and at the gross limit; selling a long is limited when it pushes an over-limit net short further; a flip starts the new side at the cap; a genuinely reducing order passes | `test_closing_a_strategy_short_cannot_breach_account_gross`, `test_reducing_gross_but_pushing_net_past_its_limit_is_limited`, `test_a_flip_starts_the_new_side_at_the_cap`, `test_an_order_that_reduces_exposure_is_never_blocked` |
| Sizing bug found by the stress run: an 11-symbol SHOCK was sized as 11 single-name events (3.3 × NW), and the net limit stopped it. Fixed. | `test_a_market_wide_shock_is_sized_as_one_market_event` |

**(b) Stress session.** The largest |position| was 300 on INTC, which equals the cap; every other symbol stayed at 72 or below.

## 2. Stop-loss: per position and per session

**(a) Tests.**

| What it shows | Test |
|---|---|
| A 4% adverse move: flatten, symbol closed 300 s, exits still allowed | `test_position_stop_on_an_adverse_move_flattens_and_closes_the_symbol` |
| $2,000 lost on one position | `test_position_stop_on_dollars_lost` |
| The grant is never stopped | `test_granted_shares_are_never_stopped` |
| −1% NW: exits only | `test_session_soft_stop_means_exits_only` |
| −2% NW: kill switch and flatten | `test_session_hard_stop_trips_the_kill_switch_and_flattens` |
| The stop takes the symbol over from the ride | `test_a_stop_takes_the_symbol_over_from_the_ride` |

**(b) Backtest, `evidence/risk_backtest_ab.txt`.** The position stop fired once:

```
POSITION STOP AMD: -7 @ avg 228.94, mark 238.47 (-4.16%, -67) → flatten, no entry for 300s
```

The same file holds the A/B comparison: P&L with the risk layer is identical to P&L with a pass-through, in all 16 tape × latency cells.

## 3. Kill switch

**(a) Tests.**

| What it shows | Test |
|---|---|
| Manual halt, flatten and reset; the CLI | `test_manual_halt_from_the_control_file_then_reset`, `test_manual_flatten_brings_the_strategy_book_to_flat`, `test_cli_writes_the_control_file` |
| Reject storm and error storm (the latter through the bot's loop) | `test_reject_storm_trips`, `test_error_storm_trips_through_the_bot` |
| Outage longer than 60 s; 3 drops in 10 min; retries while down not counted | `test_disconnect_outage_trips_but_a_quick_reconnect_does_not`, `test_disconnect_storm_trips` |
| Tripped: no new risk through `_Bot._place_order`, exits pass | `test_a_tripped_switch_sends_nothing_new_through_the_bot` |
| **Single-use commands**: halt → off three times; a stale `off` cannot reset a later automatic trip; the latch and cycles hold across three restarts | `test_commands_are_single_use_and_cycles_work`, `test_a_stale_off_cannot_reset_a_later_automatic_trip`, `test_latch_and_cycles_across_restarts`, `test_the_latch_survives_a_restart` |
| **The flatten finishes**: flatten while INTC is halted, reset, INTC resumes → the exit goes out after the grace and the strategy book reaches zero. A flatten counts as complete only when flat. | `test_intc_flatten_survives_a_halt_and_a_reset`, `test_flatten_complete_only_when_flat` |

**(b) Stress session** (`evidence/phase3_stress.log`, `evidence/phase3_stress_summary.txt`):

```
STRESS: operator wrote 'flatten' … at t394
KILL SWITCH TRIPPED: manual flatten (command file) — halting new orders and flattening the strategy book
STRESS: operator wrote 'off' at t454
KILL SWITCH RESET by operator (command file) (was: manual flatten (command file))
RISK flatten still pending for ['INTC', 'NVDA', 'TSLA'] — exits continue until flat   ← halted: still scheduled
STRESS: dropping the socket at t494
CONNECT #2 as 6_rings_trader_4                      ← back in 0.7 s, the outage trigger correctly not tripped
STRESS: teacher lifts all circuit breakers at t524
RISK EXIT DONE NVDA / TSLA / INTC: strategy position flat
```

From the summary:
- The switch went on in the **same tick** the operator wrote the command (t394), with **0 orders** in between. The command file is now read on every loop pass.
- While it was on, **7 orders** went out, all exits: buy-backs of strategy shorts from the flash crash (AAPL 59, AMD 72, AMZN 64, GOOGL 69, META 34, MSFT 40, NFLX 32).
- Every symbol the flatten took over was flat by **t530**, six ticks after the halts lifted, even though the switch had been reset at t454.

The INTC +130 left in the book at the end of the run is a *new* position. It came from the econ-print ride at t950 and was still unwinding when the session closed.

## 4. Halts: stop, no reject storm, deliberate re-entry

**(a) Tests.**

| What it shows | Test |
|---|---|
| Nothing reaches the wire on a halted symbol, not even an exit; other symbols trade | `test_no_order_reaches_the_wire_while_a_symbol_is_halted` |
| 5 s resume grace; the reaction order waits for it | `test_re_entry_waits_for_the_resume_grace`, `test_the_reaction_order_after_a_resume_waits_for_the_grace` |
| Market-wide halt until resumed | `test_market_wide_halt_blocks_everything_until_resumed` |
| A SYMBOL_HALTED reject is learned, so 10 more orders are held, not rejected | `test_a_halt_reject_is_learned_so_it_does_not_repeat` |
| **Restart and reconnect**: a market halt survives a restart and expires at the venue's end time; the trader restores it from its session state; a halt holds through a reconnect; nothing is sent before the resync | `test_market_halt_survives_a_restart_and_expires`, `test_trader_restores_market_halt_from_its_session_state`, `test_halt_holds_through_a_reconnect`, `test_nothing_is_sent_before_the_bot_has_resynced` |
| **Post-resume book**: one-sided, NaN, zero, crossed, wide and stale books are each refused | `test_post_resume_book_validation`, `test_after_the_grace_new_risk_needs_a_sane_spread` |

**(b) Stress session.**
- 49 orders, 43 fills, **0 rejects**. The bot and the venue run concurrently, so order and fill counts vary slightly between runs; every check passes in each run (a rerun from a clean checkout of this branch gave 46 orders, 45 fills, 0 rejects, PASSED).
- **0 orders** into a book the bot knew was halted.
- Orders held back by the risk layer: `MARKET_HALT` 33, `RESUME_GRACE` 5, `HALTED` 3.
- No liquidation.

## 5. Session 6 (Fri Nov 6), from the recording — Part A

This section shows the **earlier live bot**: the Week-6 trader, before the P0 fixes and before this risk layer. Source: `evidence/session6_replay_trader4.txt`. The `--via-replay` cross-check runs `scripts/replay_session.py` on the recording; its stream matched the file on every count (5 halts, 7 resumes, 3 events, 4 SSR, the IPO events, 26 of our fills).

**How the bot behaved through the scenario events** (recording + live logs, Chicago time):

| Time | Event on the venue | What our bot did |
|---|---|---|
| 15:40:23–40 | Session-band halts on NFLX and AMD, velocity halt on TSLA | Held every order on them: 0 sent, 0 fills while halted |
| 15:43:15 | VLTA bookbuild opens | Bid 50 up to $30.00, recorded by the venue |
| 15:45:16 | INTC earnings −5.8% | Shorted INTC (sell 150) in the same second |
| 15:45:27–15:50:28 | INTC velocity halt | 0 orders and 0 fills on INTC until the resume |
| 15:45:23, 15:45:40, 15:50:28, 15:51:20 | Resumes (NFLX, AMD, TSLA, INTC, TSLA) | A 1-share reaction order in the same second (the first-tick re-entry Phase 3 now forbids) |
| 15:52:33 | MSFT earnings +3.1% | Bought 140 MSFT in the same second |
| 15:53:56–15:54:12 | — | Operator restart, 16 s (neither log has an exception or traceback) |
| 16:00:20 | Econ print −2.2% | Sold across the book; one RATE_LIMITED and one SSR_RESTRICTED reject (TSLA SSR lost in the restart) |
| 16:01:21–16:06:29 | VLTA and NFLX velocity halts | Held, then a reaction order at each resume |
| 16:30:27 | Close | `RECONCILE at close vs leaderboard — OK` |

| Check | Result |
|---|---|
| Liquidation | none |
| Limits | largest \|position\| 152 (MSFT), against the live cap of 300 and the limit of 1,000. The 140-share MSFT buy at 15:52:33 while holding +32 shows the cap in force was 300, not the code default of 150. |
| Halts survived | 0 orders sent on a symbol the bot knew was halted; 0 of our fills during a halt |
| VLTA bookbuild bid | `indication recorded: 50 VLTA up to $30.00` (not allocated; the deal priced at $34) |
| Connected | 99% (2,963 of 2,979 s; one 16 s restart) |
| Rejects | 2: SSR_RESTRICTED (SSR state lost in the restart) and RATE_LIMITED (18 orders in 14 s at the econ print) |

Problems this session exposed, all fixed since:
- the same-second re-entry after every resume → fixed by the resume grace and book check;
- SSR and halt state lost on restart → now persisted;
- the order burst → a client-side token bucket.

## 6. Broker (role specifics)

`6_rings_broker` traded 953 times in Session 6. It ran Jiacheng Li's `team/broker.py`, the latest version on the `jiacheng` branch, brought onto this branch unchanged.

**(a) Tests** (`tests/test_risk_broker.py`):

| What it shows | Test |
|---|---|
| Skew moves both quotes against inventory, capped at the inventory cap | `test_skew_shades_quotes_against_inventory` |
| The spread widens to 4 × the mean mark move, capped at 2% | `test_spread_widens_with_volatility_and_is_capped` |
| Inventory cap and team limit; below the 70% equity floor, only the reducing side is quoted | `test_inventory_limits_and_equity_floor` |
| Halts cancel the quotes and block until the resume; a market halt blocks all symbols | `test_halt_cancels_quotes_and_blocks_until_resume` |
| The message budget caps requotes | `test_message_budget_caps_requotes` |

Plus Jiacheng's 9 tests in `tests/test_week6_broker.py`: closing cross, new listing, counterparty log.

**(c) From the recording.** 2 broker fills fall inside a halt window. Both are in the same tick as the halt, 13 ms and 22 ms after it: they are the prints that tripped the halt, not orders sent into it. No other broker fill touches a halted symbol.
