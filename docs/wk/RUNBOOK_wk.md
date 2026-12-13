# Run-book: seat 6_rings_trader_1 (finale bot)

Bot: `make trader TRADER_MODULE=team.trader_shipped_wk BOT=6_rings_trader_1`. Risk status lines are printed every 60 s (`RISK STATUS`, `kill … · reduce-only … · session P&L …`). The kill file is `sessions/KILL_<seat>`. Tests: `PYTHONPATH=engine:. python -m pytest tests/wk/test_runbook_wk.py -v`.

## A. "My bot disconnected"

| Step | What to do |
|---|---|
| **Symptom** | The log shows `DISCONNECT: …` then `RECONNECT in 1.4s`, or `NO DATA for 60s — dropping the socket`. The leaderboard row freezes; no `ORDER` lines. |
| **Diagnosis** | Is it one drop or flapping? Count `DISCONNECT` lines. `RISK KILL SWITCH ON (auto, clears when stable): primary disconnected for 30s` means down ≥ 30 s; `primary link flapping` means ≥ 4 drops in 300 s. Is it the primary or a secondary venue (`feed-87xx`)? Is it the network or the venue? Check whether the other venues still stream. |
| **Immediate action** | Do nothing to the bot. It retries by itself (backoff 1, 2, 4 … 30 s, × a random 0.5–1.0, `team/trader_w7.py:1282`). In-flight IOCs on that venue are dropped (`risk.py` `on_disconnect`). If the venue itself is down, touch the kill file. |
| **Reconnect** | Each connect rebuilds the book from snapshots and sets `books_ready=False`. No order goes from `on_tick`, the desk path or the news path until the first `PortfolioUpdate` gives `RESYNC from PortfolioUpdate — adopted N difference(s)`. |
| **Reconcile** | Read the `RESYNC` line: our positions and cash are replaced by the exchange's. In-flight orders are gone (IOC). Check the `open …` list in `RISK STATUS` against the leaderboard row. |
| **Resume** | A connectivity kill clears itself after 30 s of stable connection (`auto: primary stable for 30s`). A guard or session-stop kill does **not** clear: those stay off until a human decides. |
| **Tests** | `test_runbook_A_primary_drop_kills_after_30s_blocks_orders_and_clears_when_stable`, `…_reconnect_waits_double_to_30s_with_jitter`, `…_after_a_reconnect_no_order_until_the_exchange_books_are_adopted`, `…_a_drop_forgets_in_flight_orders_on_that_venue_only`, `…_flapping_primary_kills_even_if_each_drop_is_short`, `…_an_automatic_trip_survives_the_reconnect_and_a_restart` |

## B. "The book disappeared / the price went stale"

| Step | What to do |
|---|---|
| **Symptom** | No `ORDER` lines for a symbol while its tells or headlines still arrive. The bot's finale counters `no_quote` / `stale` rise (`FinaleBot.state()`). Or the log shows `RISK BLOCK feed-8773 AMD: no fresh venue reference`. |
| **Diagnosis** | Which check refused the order? **`no_quote`**: the book is empty or one-sided (`trader_finale_wk.py:365`). **`stale`**: no snapshot for 10 s (`:368`, `FINALE_BOOK_STALE_S`). **`no fresh venue reference`**: that venue sent no `ref_price` for 5 s (`:154`). In `on_tick`, the guard blocks new risk on a book that is not two-sided or whose mid has been frozen for 60 s. |
| **Immediate action** | None: these checks fail closed and nothing is sent. If only one venue is affected, the other venues keep trading. If the primary goes silent for 60 s, the watchdog drops the socket and section A applies. |
| **Prevention** | Every order is priced from a two-sided, fresh book on **its own venue**. The LULD collar is anchored to that venue's mark. A missing price is never read as a loss: equity stays on the last good mark. |
| **Recovery** | Automatic. The next fresh two-sided snapshot re-enables the symbol. After a halt there is a 5 s wait, then a tight book is needed, then orders go at half size for 30 s. |
| **Tests** | `test_runbook_B_empty_book_refuses_the_tell_then_a_fresh_snapshot_recovers`, `…_stale_book_refuses_the_tell_then_a_fresh_snapshot_recovers`, `…_secondary_venue_without_its_own_fresh_mark_fails_closed_then_recovers` (the Dec 6 12:12 failure), `…_on_tick_adds_no_risk_on_a_vanished_or_frozen_price` |

**Known limit.** A restarted process learns its opening book again. It replays its own fills into `team/risk.py` only with `FINALE_RESTORE_TAPES`, as was done live at 12:25 and 12:47. The guard's kill file keeps a tripped bot stopped across a restart.
