# Changelog

All notable changes to the team bot. Versions follow [SemVer](https://semver.org):
MAJOR for a change in how the bot is run, MINOR for a feature, PATCH for a fix.

## [Unreleased]

### Added
- `team/trader_4.py`: seat 4's entry point. It runs the bot in `team/seat4/` that traded the 2026-12-06 make-up finale block: NEWS headlines scored by a TF-IDF + logistic model exported to JSON (`news_model.py`, word-list fallback for unseen phrasings), the house desk's tells (3 or 6 shares → follow, 4 or 5 → fade; `desk_tells.py`), ARENA10 kept flat by the risk layer (`risk.py`). Self-contained: it imports no other `team/` module. Run `scripts/run_seat4.sh` or `make trader TRADER_MODULE=team.trader_4 BOT=6_rings_trader_4`; tests in `tests/seat4/`.

### Added
- `team/trader_3.py`: seat 3's entry point (one file per seat, `team/trader_<N>.py`). It runs the shipped finale bot: `make trader TRADER_MODULE=team.trader_3 BOT=6_rings_trader_3`.

### Added
- `team/kill_switch.py`: `RiskGuard` at the top of `on_tick`. It enforces a max position per symbol, a max gross notional and a daily-loss stop that flattens and then returns None for the rest of the session. Thresholds come from `GUARD_*` env vars.
- `team/trader_shipped.py`: the finale strategy behind the guard. A guard trip also latches `team/risk.py`'s kill switch and writes the kill file, so the bot stays stopped across a restart.
- Tests: `tests/test_kill_switch.py`, `tests/test_trader_shipped.py`, `tests/test_runbook.py` and the shared doubles in `tests/fakes.py`.
- CI: a coverage floor on `team/` (70 %), the offline end-to-end smoke run, `make test` and `make sim`.
- `docs/RUNBOOK.md`: the run-book for two failures, "disconnected" and "book gone / stale price".
- `SHIP_SPREAD_GATE_BPS` (feature flag, **OFF by default**): when it is set, the shipped trader drops a signal that would add risk into a spread wider than the gate. Reducing orders always go.
- `scripts/hw9_integrated_run.py` and `artifacts/`: the integrated offline run (seed 7) with its risk-adjusted table.

## [1.0.0] - 2026-12-06
- The finale bot as it ran live: `team/trader_finale.py` (the week-10 strategy, desk tells, the news model, ARENA-10 kept flat).
