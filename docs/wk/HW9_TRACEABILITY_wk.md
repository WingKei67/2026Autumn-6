# HW 9 requirements traceability: Six Rings · primary seat 6_rings_trader_1

The required runner and strategy are unchanged since `74a4f80`. The reproducible event demonstration was added in `19109e5`. Paths below are relative to `code/`, with historical logs under `artifacts/wk/`. The package root identifies the exact revision in `PACKAGE_INFO.txt`, final offline results in `VERIFICATION.txt`, and verified PR, CI and tag status in `GIT_FLOW.md`. The feature logs document the earlier baseline.

| # | Requirement | Pts | Implementation | Test / evidence | Verification | Status |
|---|---|---|---|---|---|---|
| 1.1 | ≥ 8 meaningful tests of the finale bot | 3 | `team/trader_shipped_wk.py`, `team/trader_finale_wk.py`, `team/finale_wk.py` | 72 new tests + 69 existing finale tests | 141 passed (`hw9_trader1_tests.txt`); 14/14 mutations caught (`mutation_check.txt`) | PASS |
| 1.2 | Signal math on hand-built inputs | | `finale_wk.py:170` `proba`, `:179` `direction`, `:71` `predict`, `:82` tracker | `test_news_model_logistic_probabilities_match_a_hand_computed_softmax`, `test_news_direction_tiers_on_hand_built_model`, `test_tell_size_is_the_group_total`, `test_shipped_size_rule_…` | Softmax checked to 1e-12 against a hand computation | PASS |
| 1.3 | Position / P&L accounting | | `risk.py` `_Book.fill`, `session_pnl`; `trader_shipped_wk.py:51` `OwnFills` | `test_fill_book_average_cost_cash_and_marked_pnl_by_hand`, `test_session_pnl_is_our_fills_…`, `test_granted_inventory_is_not_strategy_pnl` | Average cost, cash, fees and marked P&L match hand values | PASS |
| 1.4 | Empty / one-sided / zero / NaN book | | `kill_switch.py:250`; `trader_finale_wk.py:365` | `test_broken_books_return_none_and_never_raise[6 cases]`, `test_zero_nan_or_negative_priced_signal_is_dropped[4]`, `test_failure_injection_live_book_turns_one_sided_after_the_tell` | `None`, no exception, no false loss | PASS |
| 1.5 | Insufficient cash | | `kill_switch.py` `allow` (cash cut) | `test_insufficient_cash_cuts_or_drops_a_buy[5]` | A buy is cut to 4 shares at $1k, dropped at $100, $0 or NaN | PASS |
| 1.6 | `None` from `on_tick` | | `trader_finale_wk.py:223` `_decide` (finale preset) | `test_on_tick_of_the_finale_preset_is_none_on_a_good_market`, `test_a_strategy_exception_is_one_none_tick_not_a_dead_bot` | 50 ticks, all `None`; an exception gives `None` and the bot lives | PASS |
| 1.7 | Fixtures + `parametrize` | | `tests/wk/test_hw9_wk.py` | 5 fixtures, 8 parametrized tests | Collected | PASS |
| 1.8 | `@pytest.mark.asyncio`, awaited | | `FinaleBot.execute` / `finale_step` / `_finale_loop` / `listen` / `_run_forever` | 8 async functions (3 in `test_hw9_wk.py`, 5 in `test_runbook_wk.py`) | Run, not silently passed: a mutation of `_finale_loop` fails `test_async_finale_loop_…` | PASS |
| 1.9 | Failure injection (book disappears / invalid prices) | | as 1.4 | `test_failure_injection_book_vanishes_then_invalid_bot_returns_none[2]` | 40 ticks: vanish, then NaN/0, then raising accessors | PASS |
| 1.10 | Integration in `SimSession` | | `arena.as_signal_fn` | `test_integration_the_shipped_trader_1_bot_runs_in_the_simulator`, `test_integration_guard_stops_a_losing_strategy_inside_the_simulator` | 400 / 600 ticks | PASS |
| 1.11 | Determinism | | n/a | `test_session_is_deterministic_under_a_seed`, `test_determinism_holds_for_a_bot_that_trades_and_the_path_seed_matters` | Equal trades and equity; non-vacuity shown via `FUNDAMENTAL_SEED` (the engine ignores `seed` for prices) | PASS |
| 1.12 | Offline suite | | `tests/conftest.py`, isolated event demo | `VERIFICATION.txt` | External services unavailable. The optional Yahoo and live checks skip offline. | See extract |
| 2.1 | Max position per symbol | 2 | `kill_switch.py:65`; `risk.py:77` (+ $30k) | `test_position_cap_cuts_a_buy_to_the_shares_left` | 100 → 50 at 150 held; `None` at 200 | PASS |
| 2.2 | Max gross notional | | `kill_switch.py:66`; `risk.py:79` | `test_gross_notional_cap_cuts_a_buy` | 100 → 75 at $120k gross | PASS |
| 2.3 | Daily-loss stop → kill | | `kill_switch.py:222`; `risk.py:511` | `test_daily_loss_trips_…`, `test_risk_layer_session_hard_stop_…` | Trips at the threshold | PASS |
| 2.4 | Flatten after a breach | | `kill_switch.py:175`; `risk.py:555` | the same two tests; `test_integration_guard_stops_…` | Closes our 50 / 100 shares, never the grant; flat at the sim's end | PASS |
| 2.5 | Latched for the session | | `kill_switch.py:197`; `risk.py:418`, `:483` | `test_a_trip_latches_the_risk_layer_and_no_recovery_reset_clears_it`, `test_a_live_trip_writes_the_kill_file_…` | Survives P&L recovery, reconnect, new block, kill-file drill and restart | PASS |
| 2.6 | Risk check before signal generation | | `trader_shipped_wk.py:94`–`100`; `trader_finale_wk.py:514` | `test_the_guard_runs_before_the_strategy`, `test_async_finale_loop_generates_no_orders_while_killed` | Strategy not called (count 0) | PASS |
| 2.7 | No new orders after the trip | | `trader_shipped_wk.py:109`; `risk.py:613` | `test_async_desk_tell_path_obeys_the_guard[tripped]`, 200-tick `None` check | 0 orders | PASS |
| 2.8 | Pending orders / fills cannot bypass the limits | | `risk.py:609`, `:674` | `test_pending_orders_and_fills_count_against_the_position_cap`, `test_a_pending_sell_is_not_counted_twice_…` | In-flight counted | PASS |
| 2.9 | Operator drill vs. automatic kill | | `risk.py:483`; `scripts/finale_ctl.sh` | `test_operator_drill_kill_is_cleared_by_removing_the_kill_file` vs. 2.5 | The drill re-arms; the automatic kill does not | PASS |
| 3.1 | CI on every push: install, pytest + `--cov=team --cov-fail-under=70`, `sim.session` | 2 | `.github/workflows/checks.yml` | `gitflow/ci_runs.txt` | All three steps present | PASS |
| 3.2 | make test and make sim | | `checks.yml` | `VERIFICATION.txt` and CI step logs | Test and simulation exit codes | See extract |
| 3.3 | Green CI and ≥70% coverage | | `.github/workflows/checks.yml` | [PR #8](https://github.com/WingKei67/2026Autumn-6/pull/8), [push run](https://github.com/WingKei67/2026Autumn-6/actions/runs/49044088962) | 77.09% at `78dd9da`. See `GIT_FLOW.md` for the packaged revision. | PASS (feature) |
| 3.4 | Lint dependency installed and passing | | `requirements.txt` (`ruff`); lint step | `ci_local_ruff.txt` | All checks passed | PASS |
| 3.5 | `main` / `develop` protected | | Ruleset 29338713 + `main` protection | `gitflow/branch_protection.txt` | 2 approvals, no force push / deletion | PASS |
| 3.6 | Feature PR → develop with the template | | [PR #2](https://github.com/WingKei67/2026Autumn-6/pull/2) | `gitflow/pr2.txt` | What / Why / How tested / Rollback | PASS |
| 3.7 | Red then green CI on the same PR | | PR #2 | runs 48916386906 (failure) → 48916570705 (success) | Red = 7 `test_spread_gate` failures (tests first) | PASS |
| 3.8 | Approval by a non-author teammate | | PR #2 | SevvvenLi APPROVED 02:18:13Z (author yirans7) | | PASS |
| 3.9 | Flag OFF by default + OFF-path test | | `team/trader_shipped.py` `SHIP_SPREAD_GATE_BPS` | `tests/test_spread_gate.py` | Passes in the suite | PASS |
| 3.10 | MINOR and changelog | | `CHANGELOG.md` 1.1.0, `19109e5` | `GIT_FLOW.md` and `evidence/git_tag_n1.txt` | Tag and target verified separately from changelog | See Git record |
| 3.11 | Hotfix from main, PATCH, back-merge | | Main and develop history | `GIT_FLOW.md`, `evidence/git_log_graph_all.txt` | Check tag target and ancestry | See Git record |
| 3.12 | Full Git outputs | | `git tag -n1` and `git log --graph --oneline --decorate --all` | `evidence/git_tag_n1.txt`, `evidence/git_log_graph_all.txt` | Isolated remote clone | See Git record |
| 4.1 | Unlock level in one sentence, with code | 2 | `finale_wk.py:155`, `:170`, `:67`; `trader_finale_wk.py:354` |  `HW9_WRITEUP.md` | Level 6, OPTION E | PASS |
| 4.2 | The homework's run with the real bot | | `scripts/hw9_integrated_run_wk.py` | `finale_summary.txt`, `finale_run.json` (commit `74a4f80`) | 2,000 ticks, seed 7, AAPL/NVDA/TSLA, `ShippedFinaleTraderWK` | PASS |
| 4.3 | Committed artifacts: summary, CSV, P&L plot, equity | | `artifacts/wk/` | `finale_session.csv` (0 trades), `finale_equity.csv` (2,001 points), plot in `finale_summary.txt` | Present | PASS |
| 4.4 | Table: return, vol, Sharpe-like, max drawdown, `score_equity`, turnover, taker fees, maker rebates | | `hw9_integrated_run_wk.py` `metrics()` | `finale_metrics.md` | Score −1.0000 from `score_equity` itself | PASS |
| 4.5 | Definitions consistent; fees reconcile; grant not counted as profit | | `metrics()` docstring | `tests/wk/test_hw9_metrics_wk.py` (4 tests on a trading session) | Ledger reconciles to 1e-9 | PASS |
| 4.6 | Supplementary desk and NEWS run | | `scripts/hw9_events_wk.py` | `tests/wk/test_hw9_events_wk.py`, `supplementary_events.json` | Four fills, −$1.645 net, grant preserved, session closed | PASS |
| 5.1 | Run-book: disconnected | 1 | `docs/wk/RUNBOOK_wk.md` A; `trader_w7.py:1282` backoff | `tests/wk/test_runbook_wk.py` A (6 tests) | Pass | PASS |
| 5.2 | Run-book: book gone / stale | | `RUNBOOK_wk.md` B; `trader_finale_wk.py:365`, `:368`, `:154` | `test_runbook_wk.py` B (4 tests) | Pass | PASS |
