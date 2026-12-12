# Trader 1 tests — accounting for all 174 original test cases (ported 2026-12-11)

The Trader 1 tests are those that exercise `team/trader.py` and its four modules at `ee28a88`. They live in 13 test files, 174 cases (`pytest --co`).
All 174 pass at `ee28a88`. On develop they are `tests/wk/test_wk_<name>.py`; only the imports changed (`team.X` → `team.X_wk`, `tests.test_trader1_*` → `tests.wk.test_wk_trader1_*`).

| original file (`ee28a88`) | cases | at `ee28a88` | on develop | needed the restored isolation fixture |
|---|---:|---|---|---:|
| `tests/test_inventory_risk.py` | 21 | 21 passed | 21 passed | 0 |
| `tests/test_ledger.py` | 34 | 34 passed | 34 passed | 0 |
| `tests/test_cash_residual_reconciliation.py` | 4 | 4 passed | 4 passed | 0 |
| `tests/test_phase1_final.py` | 5 | 5 passed | 5 passed | 0 |
| `tests/test_reconnect.py` | 2 | 2 passed | 2 passed | 0 |
| `tests/test_short_gate_recovery.py` | 19 | 19 passed | 19 passed | 0 |
| `tests/test_trader1_execution.py` | 8 | 8 passed | 8 passed | 0 |
| `tests/test_trader1_exit_e2e.py` | 16 | 16 passed | 10 passed, 6 skipped | 10 |
| `tests/test_trader1_integration.py` | 16 | 16 passed | 16 passed | 0 |
| `tests/test_trader1_inventory_stop.py` | 24 | 24 passed | 24 passed | 13 |
| `tests/test_trader1_profit_switches.py` | 7 | 7 passed | 7 passed | 0 |
| `tests/test_trader1_shorts.py` | 15 | 15 passed | 15 passed | 5 |
| `tests/test_wire.py` | 3 | 3 passed | 3 passed | 0 |
| **total** | **174** | **174 passed** | **168 passed, 6 skipped** | **28** |

**Fixed (28).** These 28 cases first failed on develop, and none of them needed a test or expectation changed.
The original `tests/conftest.py` had an autouse fixture that points `team.trader.STATE_DIR` at a per-test tmp dir. Develop's shared conftest does not, so the port first lacked it.
Without it, one test persisted `team/state/trader_alpha_risk.json` and the next test restored from it. `tests/wk/conftest.py` restores that fixture, for `team.trader_wk`, scoped to `tests/wk/`.
The 28 cases, re-derived on 2026-12-11 by running with the fixture removed:

- `test_wk_trader1_exit_e2e.py::test_exit_ignores_cash_reserve_gross_cap_equity_floor_and_inactive_week`
- `test_wk_trader1_exit_e2e.py::test_exit_outranks_alpha_entry_reaction_and_resume_probe`
- `test_wk_trader1_exit_e2e.py::test_partial_fill_terminal_release_retry_and_reconciliation`
- `test_wk_trader1_exit_e2e.py::test_quantity_clamped_to_position_and_never_flips_short`
- `test_wk_trader1_exit_e2e.py::test_inflight_entry_delays_exit_only_until_terminal_confirmation`
- `test_wk_trader1_exit_e2e.py::test_stalled_inflight_fails_closed_to_reconnect_and_exit_resumes`
- `test_wk_trader1_exit_e2e.py::test_rejected_exit_logged_as_unprotected_and_retried_only_after_resync`
- `test_wk_trader1_exit_e2e.py::test_velocity_halt_mid_exit_preserves_remainder`
- `test_wk_trader1_exit_e2e.py::test_stale_snapshot_and_week_transition_preserve_pending_exit`
- `test_wk_trader1_exit_e2e.py::test_grant_onto_pending_exit_exits_only_the_triggered_lots`
- `test_wk_trader1_inventory_stop.py::test_initial_inventory_is_not_stop_liquidated_by_default[ENDOWMENT]`
- `test_wk_trader1_inventory_stop.py::test_initial_inventory_is_not_stop_liquidated_by_default[LEGACY]`
- `test_wk_trader1_inventory_stop.py::test_initial_inventory_is_not_stop_liquidated_by_default[IPO]`
- `test_wk_trader1_inventory_stop.py::test_cold_start_without_state_adopts_legacy_at_mark_no_liquidation`
- `test_wk_trader1_inventory_stop.py::test_exit_obeys_reconciliation_and_execution_guards[pending_entry]`
- `test_wk_trader1_inventory_stop.py::test_exit_sells_above_gross_cap_and_blocks_rebuy`
- `test_wk_trader1_inventory_stop.py::test_week_zero_allows_only_exit_reductions`
- `test_wk_trader1_inventory_stop.py::test_grant_onto_pending_exit_is_endowment_and_kept`
- `test_wk_trader1_inventory_stop.py::test_after_exit_only_fresh_event_plan_may_buy_and_no_reaction_bids`
- `test_wk_trader1_inventory_stop.py::test_trigger_drops_plans_and_pending_exit_symbol_gets_no_new_plan`
- `test_wk_trader1_inventory_stop.py::test_halt_resume_exit_is_the_post_resume_order`
- `test_wk_trader1_inventory_stop.py::test_risk_state_persisted_by_bot_and_restored_by_new_process`
- `test_wk_trader1_inventory_stop.py::test_strategy_budget_limits_entry_size`
- `test_wk_trader1_shorts.py::test_short_plan_only_for_negative_news_with_edge_after_costs[-0.03-True]`
- `test_wk_trader1_shorts.py::test_short_plan_only_for_negative_news_with_edge_after_costs[-0.025-True]`
- `test_wk_trader1_shorts.py::test_no_short_while_inventory_remains_then_short_within_limits`
- `test_wk_trader1_shorts.py::test_cover_reasons_trough_and_squeeze`
- `test_wk_trader1_shorts.py::test_legacy_trim_sells_only_initial_inventory_into_the_overshoot`

**Skipped, not removed (6).** These are the end-to-end replays in `test_wk_trader1_exit_e2e.py`. They stay in the file, unchanged, under `@pytest.mark.skip(reason=NOT_PORTED)`, so every run reports them:
`test_replay_synthetic_nflx_failure_prevented[thin]`, `[mixed]`, `test_replay_week0_orphan_exit_with_partial_fills`,
`test_replay_historical_nflx_oct29_failure_prevented`, `test_replay_restart_mid_exit_after_recovery_resumes_from_saved_state`,
`test_replay_nov02_restart_does_not_liquidate_on_historical_basis`.
Each runs `python -m research.nflx_replay`. That module needs `research/harness.py`, which imports the Trader 1 research line's broker (`team/broker.py` at `ee28a88` is a 370-line broker strategy; develop's is the course template), `research/strategies.py`, `alpha_lab/` and `sim/`.
The two historical cases also read seat logs that were never in git (`logs/` is ignored).
Porting that harness would bring a second broker and the research tree into develop, so it is out of this PR's scope. To run them as written:

```
git worktree add ../t1 ee28a88 && cd ../t1
PYTHONPATH=engine:. pytest tests/test_trader1_exit_e2e.py     # 16 passed (2026-12-11)
PYTHONPATH=engine:. pytest tests/                               # full original suite: 573 passed, 3 skipped
```

**Consolidated or excluded:** none. **Added (8):** 5 integration-boundary tests and 3 seat-entry tests (`team/trader_1.py`).
