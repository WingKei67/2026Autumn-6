
# Changelog

All notable changes to the team bot. Versions follow [SemVer](https://semver.org):
MAJOR for a change in how the bot is run, MINOR for a feature, PATCH for a fix.

## [Unreleased]

## [1.1.1] - 2026-12-12

### Fixed

- Git now ignores `.venv` and `venv` symlinks as well as directories. Worktrees sharing an external Python environment no longer expose its local path to accidental commits.

## [1.1.0] - 2026-12-12

The team ships all four seat entry points and guarded finale bots for seats 1 and 3.
The archived October trader, matching README, research check and 22 tests from
`fc80668` remain together in `legacy_fc80668/`. The current entry points use `team/`.

### Added

- `team/trader_2.py` runs the seat 2 finale bot. See PR #7 for seat-specific tests and results.
- `scripts/hw9_events_wk.py` exercises Trader 1 on the in-memory exchange with a desk order and a NEWS broadcast. Four fills, kill-file flattening and reconciliation are tested separately from the required 2,000 ticks.

- `team/trader_1.py`: seat 1's entry point (one file per seat). It runs the trader_1 finale bot as it ran live on Dec 6: `make trader TRADER_MODULE=team.trader_1 BOT=6_rings_trader_1`.
- `team/trader_finale_wk.py` + `team/finale_wk.py`: the trader_1 finale bot (desk tells, NEWS, ARENA-10 flat), its research (`research/phase5/`), operator script (`scripts/finale_ctl.sh`), monitor, rehearsal and `make demo-wk` / `make finale-wk-replay`. Renamed from `team/trader_finale.py` / `team/finale.py` (the names it had live; commits 61593a3, 3c1927e, 76628a6) so it no longer collides with trader_3's `team/trader_finale.py`.
- `team/trader_wk.py` (+ `team/{event2,inventory_risk,ledger,risk}_wk.py`): Trader 1, seat 1's season strategy, from ee28a88; tests in `tests/wk/`.
- `team/trader_3.py`: seat 3's entry point (one file per seat, `team/trader_<N>.py`). It runs the shipped finale bot: `make trader TRADER_MODULE=team.trader_3 BOT=6_rings_trader_3`.
- `team/trader_4.py`: seat 4's entry point. It runs the bot in `team/seat4/` that traded the 2026-12-06 make-up finale block: NEWS headlines scored by a TF-IDF + logistic model exported to JSON (`news_model.py`, word-list fallback for unseen phrasings), the house desk's tells (3 or 6 shares → follow, 4 or 5 → fade; `desk_tells.py`), ARENA10 kept flat by the risk layer (`risk.py`). Self-contained: it imports no other `team/` module. Run `scripts/run_seat4.sh` or `make trader TRADER_MODULE=team.trader_4 BOT=6_rings_trader_4`; tests in `tests/seat4/`.
- `make wheelhouse` / `make install-offline`: install without network from a prebuilt wheelhouse (built once, online, on the same OS/CPU/Python). Plain `make install` still needs PyPI.
- `team/kill_switch.py`: `RiskGuard` at the top of `on_tick`. It enforces a max position per symbol, a max gross notional and a daily-loss stop that flattens and then returns None for the rest of the session. Thresholds come from `GUARD_*` env vars.
- `team/trader_shipped.py`: the finale strategy behind the guard. A guard trip also latches `team/risk.py`'s kill switch and writes the kill file, so the bot stays stopped across a restart.
- Tests: `tests/test_kill_switch.py`, `tests/test_trader_shipped.py`, `tests/test_runbook.py` and the shared doubles in `tests/fakes.py`.
- CI: a coverage floor on `team/` (70 %), the offline end-to-end smoke run, `make test` and `make sim`.
- `docs/RUNBOOK.md`: the run-book for two failures, "disconnected" and "book gone / stale price".
- `SHIP_SPREAD_GATE_BPS` (feature flag, **OFF by default**): when it is set, the shipped trader drops a signal that would add risk into a spread wider than the gate. Reducing orders always go.
- `scripts/hw9_integrated_run.py` and `artifacts/`: the integrated offline run (seed 7) with its risk-adjusted table.
- `team/trader_shipped_wk.py`: trader_1's finale bot (`team/trader_finale_wk.py`, unchanged) behind `team/kill_switch.py`'s guard at the top of `on_tick`; the daily loss is measured on the seat's own fills, never the grant, and a trip latches `team/risk.py`'s kill switch. HW 9 for seat 1: tests in `tests/wk/test_hw9_wk.py`, `tests/wk/test_runbook_wk.py`, `tests/wk/test_hw9_metrics_wk.py`; `scripts/hw9_integrated_run_wk.py` and `artifacts/wk/`; `scripts/hw9_mutation_check_wk.py`; `docs/wk/HW9_wk.md`, `docs/wk/RUNBOOK_wk.md`.

## [1.0.0] - 2026-12-06

- The finale bot as it ran live: `team/trader_finale.py` (the week-10 strategy, desk tells, the news model, ARENA-10 kept flat).
