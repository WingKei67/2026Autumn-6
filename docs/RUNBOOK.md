# Run-book: trader_3 (shipped finale bot)

Bot: `make trader TRADER_MODULE=team.trader_shipped BOT=6_rings_trader_3`. It is the finale strategy (`team/trader_finale.py`) with the kill switch (`team/kill_switch.py`) at the top of `on_tick`.
Where to look: the console log, `python scripts/monitor.py` (live health), and the decision log in `sessions/` (`python scripts/monitor.py --at 14:32` shows what the bot was thinking at that minute).
Manual stop: `touch sessions/KILL_6_rings_trader_3`. Write `flatten` in the file to also close positions. Delete the file to trade again.

## 1. "My bot disconnected"

**Symptom.** The log prints `DISCONNECT: …` and then `RECONNECT in N s`. `monitor.py` shows no new frames and the watchdog's "quiet" alert. After 30 s the log prints `RISK KILL SWITCH ON (auto, clears when stable): primary disconnected for 30s`. The fills stop.

**Diagnosis.**
1. Is it us or the venue? `curl https://<arena>/api/venues` (no token needed). If the venue is down for every team, it is not our bug.
2. Is it a drop or flapping? Count the `CONNECT #n` lines. Four drops in 300 s latch a "flapping" kill.
3. Were we in the middle of something? Read the decision log just before the drop for orders still in flight.

**Action.**
- **Do nothing for the first minutes.** The bot reconnects by itself, with a backoff of 1, 2, 4 … 30 s plus jitter. After it reconnects it sends **nothing** until the exchange's books and positions have resynced (`books_ready`). The connectivity kill clears itself once the link has been stable for 30 s.
- **Never start a second copy of the seat.** Two processes would double every order.
- If the link is still down after about 5 min, or it keeps flapping: `echo flatten > sessions/KILL_6_rings_trader_3`, stop the process, then restart it once the venue is back. Compare positions with the leaderboard before you delete the kill file.
- If the daily-loss stop had fired before the drop, it stays fired across both a reconnect and a restart. The trip writes the kill file. Delete that file only when you have decided to trade again.

**Regression tests** (`tests/test_runbook.py`):
- `test_runbook_1_disconnect_kills_after_30s_and_clears_when_stable` (async; the socket drops mid-session)
- `test_runbook_1_after_a_reconnect_no_order_until_books_resync`
- `test_runbook_1_a_guard_trip_survives_the_reconnect`
- `test_runbook_1_a_guard_trip_survives_a_process_restart`
- `test_runbook_1_reconnect_backoff_doubles_and_caps`

## 2. "The book disappeared / the price went stale"

**Symptom.** A symbol vanishes from the feed, or its quotes come back one-sided, NaN or 0. Or the mid stops moving while other symbols still tick. `monitor.py` shows the symbol with no mid. The guard counters `no_book` and `stale` rise, and the bot stops trading that symbol.

**Diagnosis.**
1. Halt or outage? Look for `TRADING_HALT` / `MARKET_HALT` events, or `SYMBOL_HALTED` rejects, in the log. A halt is normal. The risk layer blocks the symbol and re-enters after the resume (a delay, then reduced size).
2. One symbol or all of them? If everything froze, treat it as failure 1 (the feed is dead even though the socket is open).
3. Are we holding it? The guard marks our equity at the last good price, so a missing book does not fake a loss and does not trip the daily-loss stop.

**Action.**
- **The bot handles it.** No order that adds risk goes out on a symbol unless its book is two-sided right now and its mid has moved within the last 60 s (`GUARD_STALE_S`). Closing orders are still allowed. A NaN- or 0-priced signal is dropped. A tick where a held symbol has never had a price sends nothing at all. When a fresh two-sided price arrives, trading resumes by itself.
- If a held symbol stays dark for a long time and the position matters, flatten it by hand with the kill file (`flatten`). Do not guess a price.
- If every symbol is stale, follow failure 1.

**Regression tests** (`tests/test_runbook.py`; failure injection in `tests/test_trader_shipped.py`):
- `test_runbook_2_book_disappears_then_returns`
- `test_runbook_2_bad_quotes_send_nothing[nan|zero|ask-only|bid-only]`
- `test_runbook_2_closing_is_still_allowed_on_a_one_sided_book`
- `test_runbook_2_stale_price_blocks_new_risk_until_it_moves`
- `test_runbook_2_live_tell_overlay_needs_a_two_sided_book`
- `test_failure_injection_book_vanishes_then_nan_bot_returns_none`
