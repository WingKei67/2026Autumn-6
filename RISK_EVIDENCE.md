# RISK_EVIDENCE.md — every guard fires (Team 6 Rings, Phase 3)

**Team:** Yao Zhao, Zhuoyan Ma, Jiacheng Li, Yiran Shao · **Seat:** `6_rings_trader_4`

Each guard has three kinds of evidence:
- **(a)** unit tests in `tests/test_risk_*.py`, 32 in total;
- **(b)** annotated lines from a local stress session run against the real exchange engine;
- **(c)** for Session 6, what the bot actually did, taken from the recording.

How to reproduce:

```
python -m pytest tests/test_risk_limits.py tests/test_risk_stops.py tests/test_risk_killswitch.py tests/test_risk_halts.py -v
                                    # 32 passed → evidence/pytest_phase3_risk.txt
python -m pytest tests -q           # whole suite: 296 passed
python scripts/run_phase3_stress.py # → evidence/phase3_stress.log, evidence/phase3_stress_summary.txt
python scripts/session_evidence.py sessions/session_week06_20261106_214023_market.jsonl \
    logs/6_rings_trader_4_20261106_152703.log logs/6_rings_trader_4_20261106_155412.log \
    --seat 6_rings_trader_4 --seat-cap 300 --utc-offset -6 --via-replay
                                    # → evidence/session6_replay_trader4.txt
```

**About the stress session.** `scripts/run_phase3_stress.py` is a local, accelerated run, not a Friday recording.
- It starts a real `ExchangeServer` with the week-6 scenario (INTC and MSFT earnings, the VLTA IPO, an econ print). Our bot connects over a real WebSocket, and a local market maker supplies liquidity.
- On top of the scenario it injects, in this order: a halt on INTC mid-ride, a market-wide flash crash, a human `flatten`, then `off`, and finally a dropped socket.
- The bot's clock runs in venue ticks, so a threshold written as "5 s" below means 5 ticks there.

## 1. Hard limits, checked before an order is emitted

**(a) Tests:** all in `test_risk_limits.py`.

| What it shows | Test |
|---|---|
| An order is clipped to the position cap | `test_position_limit_clips_an_order_to_what_fits` |
| The short side has the same cap | `test_short_side_has_the_same_cap` |
| Orders in flight count toward the cap | `test_orders_in_flight_count_toward_the_limit` |
| The gross notional limit clips | `test_gross_notional_limit` |
| The net notional limit clips | `test_net_notional_limit` |
| An order that reduces exposure is never blocked | `test_an_order_that_reduces_exposure_is_never_blocked` |
| The price collar blocks a fat-finger price | `test_price_collar_blocks_a_fat_finger_price` |
| The per-order notional cap | `test_one_order_notional_cap` |
| At the cap, **nothing** reaches the wire; below it, only what fits (through `_Bot._place_order` with the wire recorded) | `test_breaching_order_never_reaches_the_wire` |
| The strategy's own `signals()` clips before emitting | `test_strategy_signals_are_checked_before_they_are_emitted` |

**(b) The limit caught a real bug.** In the first stress run, the market-wide flash crash made the strategy size its shock trade as 11 single-name events, 11 × 0.30 × NW. The net-notional limit stopped it:

```
RISK CLIP sell META 102 → 40 (GROSS_NOTIONAL)
RISK CLIP sell AMD 150 → 1 (NET_NOTIONAL)
RISK BLOCK sell AAPL 85 → 0 (NET_NOTIONAL)        ← and 5 more like it
```

We fixed the sizing: a shock on several symbols now splits the 0.6 × NW market budget across them. The regression test is `test_a_market_wide_shock_is_sized_as_one_market_event`. In the final run no order needed a NET_NOTIONAL clip. The largest |position| was 300, on INTC, which equals the cap and does not exceed it; VLTA reached 299.

## 2. Stop-loss: per position and per session

**(a) Tests:** all in `test_risk_stops.py`.

| What it shows | Test |
|---|---|
| A 4% adverse move triggers a stop: flatten, entries on the symbol refused for 300 s, exits still allowed | `test_position_stop_on_an_adverse_move_flattens_and_closes_the_symbol` |
| $2,000 lost on one position triggers a stop | `test_position_stop_on_dollars_lost` |
| A 10% market drop on the granted shares stops nothing | `test_granted_shares_are_never_stopped` |
| At −1% of NW: exits only | `test_session_soft_stop_means_exits_only` |
| At −2% of NW: kill switch and flatten of every strategy position | `test_session_hard_stop_trips_the_kill_switch_and_flattens` |
| A stop takes the symbol over from the running ride | `test_a_stop_takes_the_symbol_over_from_the_ride` |

**(b) In the backtest.** On the recorded sessions (`week6/event_rider_backtest.py`), the position stop fired once:

```
risk: POSITION STOP AMD: -7 @ avg 228.94, mark 238.47 (-4.16%, -67) → flatten, no entry for 300s
risk: STOP DONE AMD: strategy position flat
```

That AMD position was a small leftover short of 7 shares.

## 3. Kill switch: automatic and human

**(a) Tests:** all in `test_risk_killswitch.py`.

| What it shows | Test |
|---|---|
| A manual `halt` from the control file, then `off` | `test_manual_halt_from_the_control_file_then_reset` |
| A manual `flatten` exits every strategy position | `test_manual_flatten_brings_the_strategy_book_to_flat` |
| The CLI writes the control file | `test_cli_writes_the_control_file` |
| A reject storm (3 in 30 s) trips it | `test_reject_storm_trips` |
| An error storm trips it, through the bot's real loop | `test_error_storm_trips_through_the_bot` |
| A 75 s outage trips it, a 2 s blip does not, and retries while down are not counted | `test_disconnect_outage_trips_but_a_quick_reconnect_does_not` |
| 3 drops in 10 minutes trip it | `test_disconnect_storm_trips` |
| The latch survives a restart | `test_the_latch_survives_a_restart` |
| A tripped switch sends no new risk through `_Bot._place_order`, while exits pass | `test_a_tripped_switch_sends_nothing_new_through_the_bot` |

**(b) A human pulled the switch mid-session** (`evidence/phase3_stress.log`):

```
11:17:50,067 SHOCK flash_crash → Flash crash: all assets -3.3%
11:17:50,365 STRESS: operator wrote 'flatten' to …/6_rings_trader_4.kill at t394
11:17:50,994 KILL SWITCH TRIPPED: manual flatten (control file) — halting new orders and flattening the strategy book
11:17:51,005 RIDE INTC handed to the risk layer (stop / flatten)
11:17:51,005 RISK BLOCK sell INTC 130 → 0 (HALTED)      ← INTC is halted: the exit waits, no reject
11:17:52,608 STRESS: operator wrote 'off' at t454
11:17:52,996 KILL SWITCH RESET by operator (control file) (was: manual flatten (control file))
11:17:54,098 DISCONNECT: exchange closed the connection  ← induced drop
11:17:54,725 CONNECT #2 as 6_rings_trader_4             ← back in 0.6 s: outage trigger correctly NOT tripped
```

The bot picked up the switch about 0.6 s after the operator wrote it, because the control file is read once a second. While it was tripped, no new risk went out. The INTC exit waited for the halt to end and was never sent into a halted book.

## 4. Halts and shocks: stop, no reject storm, deliberate re-entry

**(a) Tests:** all in `test_risk_halts.py`. Each uses the exact payload the engine broadcasts.

| What it shows | Test |
|---|---|
| No order reaches the wire on a halted symbol, not even an exit; other symbols keep trading | `test_no_order_reaches_the_wire_while_a_symbol_is_halted` |
| Re-entry waits out the 5 s resume grace | `test_re_entry_waits_for_the_resume_grace` |
| After the grace, new risk needs a sane spread; exits do not | `test_after_the_grace_new_risk_needs_a_sane_spread` |
| A market-wide halt blocks everything until it resumes | `test_market_wide_halt_blocks_everything_until_resumed` |
| A SYMBOL_HALTED reject is learned, so the next 10 orders are held instead of rejected | `test_a_halt_reject_is_learned_so_it_does_not_repeat` |
| The bot's reaction order after a resume goes out only after the grace | `test_the_reaction_order_after_a_resume_waits_for_the_grace` |

**(b) The stress session** (`evidence/phase3_stress_summary.txt`):

```
orders sent / fills / rejects             : 45 / 45 / 0
orders into a book the bot knew was halted: 0
largest |position| per symbol             : INTC 300, VLTA 299, all others ≤ 120  (cap 300) → within
liquidated                                : False
held back by the risk layer               : {'RESUME_GRACE': 1, 'HALTED': 6}
```

And the re-entry after the injected INTC halt:

```
11:17:45,639 TRADING_HALT INTC (stress: circuit breaker mid-ride) — holding orders on it
11:17:46,641 TRADING_RESUMED INTC — resuming activity
11:17:46,752 RISK BLOCK sell INTC 150 → 0 (RESUME_GRACE)   ← first tick after the resume: held
11:17:46,828 Order sent: sell 150 INTC @ 23.27 (IOC)         ← after the grace, deliberately
```

## 5. Session 6 (Fri Nov 6), from the recording — Part A

Source: `evidence/session6_replay_trader4.txt`, produced by `scripts/session_evidence.py`. It reads the venue's recording and our two live logs; the bot was restarted once at 15:53. With `--via-replay` it also runs `scripts/replay_session.py` on the recording and checks the stream frame by frame. Every count matched:

| What was counted | In the file | In the replay stream |
|---|---|---|
| TRADING_HALT | 5 | 5 |
| TRADING_RESUMED | 7 | 7 |
| CALENDAR_EVENT | 3 | 3 |
| SSR_ON | 4 | 4 |
| IPO_OPEN, IPO_PRICED, IPO_LISTED | 1 each | 1 each |
| Our fills | 26 | 26 |

| Check | Result |
|---|---|
| Liquidation | none: 0 events on the tape, 0 in our logs |
| Limits respected | largest \|position\| 152 (MSFT), against a seat cap of 300 and a scenario limit of 1,000 |
| Halts survived | 0 orders sent on a symbol the bot knew was halted; 0 of our fills during any halt |
| VLTA bookbuild bid | 15:43:15: `indication recorded: 50 VLTA up to $30.00`. It was not allocated, because the deal priced at $34. |
| Connected ≥ 80% | 99%: the logs cover 2,963 s of the 2,979 s block; the restart gap was 16 s |
| Rejects | 2 (SSR_RESTRICTED on TSLA right after the restart, and RATE_LIMITED). Fewer than 10. |

Session 6 also showed us two problems. Both are fixed and tested:

1. **Re-entry in the same second as the resume.** After all 7 resumes, the Nov 6 bot sent its reaction order within the same second. That is exactly what Phase 3 says not to do. The 5 s grace and the spread check now hold those orders (see §4).
2. **The two rejects.** The TSLA SSR reject came from SSR state lost in the restart: the venue never re-sends SSR_ON. The RATE_LIMITED reject came from a burst of 18 orders in 14 s at the econ print. Both were fixed after Nov 6: SSR and halt state now survive a restart, and a client-side token bucket limits our order rate. Now a SYMBOL_HALTED reject is learned instead of repeated, and three rejects in 30 s trip the kill switch.
