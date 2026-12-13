# Six Rings · HW 9 team report

**Required experiment** · Trader 1 · `6_rings_trader_1`

Owner: Yao Zhao. The bot is `team/trader_finale_wk.py` (with `team/finale_wk.py`). This is the code that traded the Dec 6 finale on this seat: release `61593a3`, then hotfixes `3c1927e` and `76628a6`. It was renamed on Dec 11 with its logic unchanged.

HW 9 ships it as `team/trader_shipped_wk.py`: the same strategy with a guard at the top of `on_tick`. No signal, model or risk limit was changed. Run it with `make trader TRADER_MODULE=team.trader_shipped_wk BOT=6_rings_trader_1`.

**Team attribution.** Yao Zhao's Trader 1 supplies the required experiment and run-book. Yiran Shao's Trader 3 contributes the shared guard, fixtures, failure tests, spread gate and CI. Its independent heartbeat run appears only in the comparison below. [Yiran's original report](https://github.com/WingKei67/2026Autumn-6/blob/04e30b5/docs/HW9.md) records that earlier snapshot. PRs [#4](https://github.com/WingKei67/2026Autumn-6/pull/4), [#5](https://github.com/WingKei67/2026Autumn-6/pull/5), [#6](https://github.com/WingKei67/2026Autumn-6/pull/6) and [#7](https://github.com/WingKei67/2026Autumn-6/pull/7) integrate seats 3, 1, 4 and 2 respectively.

**Unlock level, in one sentence.** The bot claims Level 6, OPTION E (an ML signal trained offline and deployed as constants):
- **News model.** A logistic regression trained on the course's 1,000 practice headlines, exported to `team/models/news_v1.json`. `NewsModel.load` is at `team/finale_wk.py:155`; `proba` / `direction` are at `:170` / `:179`.
- **Desk-tell rule.** A size rule fit on week-9 sessions 0–139 and held out on 140–199, stored in `team/models/desk_tell_v1.json` and loaded by `DeskTellModel.load` (`:67`).
- **Execution.** Both trade through `FinaleBot.execute` (`team/trader_finale_wk.py:354`), on the venue that printed the event.

The claim is about the technique, not about profit.

## 1. Test suite (3 pts)

**Original feature suite at `78dd9da`** · `PYTHONPATH=engine:. python -m pytest tests/ -q` gives **1,178 passed, 8 skipped, 0 failed** on the full repository (`artifacts/wk/ci_local_pytest_cov.txt`; that machine had a network connection, so see the offline run below).
- **Skips:** 6 are Trader 1 season end-to-end tests that need a research harness not ported to develop (`docs/wk/TRADER1_TESTS_wk.md`), 1 needs course data that is not in git, and 1 is the live-connect check, which needs `EXCHANGE_URL`, i.e. a network.

**Original Trader 1 extract at `78dd9da`**, with external network blocked (macOS `sandbox-exec`; loopback allowed for the local websocket tests): **1,167 passed, 3 skipped, 0 failed**, coverage of `team/` 76.93 %.
- The package leaves out `tests/wk/test_wk_trader1_exit_e2e.py` (16 tests, Trader 1's season strategy), because it hard-codes a local log directory.
- `tests/test_smoke.py::test_yfinance_live_price`, the course template's Week-0 check, calls Yahoo when the network is up; offline it skips. It is the only test that touches an external service.

**Release test.** `tests/wk/test_hw9_events_wk.py` adds a subprocess test that runs the supplementary exchange twice and compares each result against the committed record. See the final package verification for the combined suite and coverage.

**Trader 1's HW 9 tests** · 72 new tests in `tests/wk/test_hw9_wk.py` (58), `tests/wk/test_runbook_wk.py` (10) and `tests/wk/test_hw9_metrics_wk.py` (4). They sit on top of the 69 finale tests already in `tests/test_finale_wk.py`; all 141 pass (`artifacts/wk/hw9_trader1_tests.txt`).

| Requirement | Tests (all in `tests/wk/test_hw9_wk.py` unless named) |
|---|---|
| Signal math, hand-built inputs | `test_news_model_logistic_probabilities_match_a_hand_computed_softmax`, `test_news_direction_tiers_on_hand_built_model`, `test_tell_size_is_the_group_total`, `test_shipped_size_rule_follow_3_6_fade_4_5_abstain_rest` |
| Position / P&L accounting | `test_fill_book_average_cost_cash_and_marked_pnl_by_hand`, `test_session_pnl_is_our_fills_on_every_venue_marked_at_that_venue`, `test_granted_inventory_is_not_strategy_pnl` |
| Empty, one-sided, zero, NaN, inf book | `test_broken_books_return_none_and_never_raise[empty, bid-only, ask-only, nan, zero, inf]`, `test_zero_nan_or_negative_priced_signal_is_dropped` |
| Insufficient cash | `test_insufficient_cash_cuts_or_drops_a_buy[100k, 1k, 100, 0, nan]` |
| `None` from `on_tick` | `test_on_tick_of_the_finale_preset_is_none_on_a_good_market`, `test_a_strategy_exception_is_one_none_tick_not_a_dead_bot` |
| Fixtures, `parametrize` | `clock`, `limits`, `bot`, `market`, `portfolio` fixtures; 8 parametrized tests |
| `@pytest.mark.asyncio` (8 async test functions, all awaited) | `test_async_desk_tell_path_obeys_the_guard[armed, tripped]`, `test_async_finale_loop_generates_no_orders_while_killed`, `test_failure_injection_live_book_turns_one_sided_after_the_tell`, and five run-book tests |
| Failure injection | `test_failure_injection_book_vanishes_then_invalid_bot_returns_none`: the book vanishes at tick 10, turns NaN/zero at 20 and the accessors raise at 30. `on_tick` returns `None`, never raises, and records no false loss. |
| SimSession integration | `test_integration_the_shipped_trader_1_bot_runs_in_the_simulator`, `test_integration_guard_stops_a_losing_strategy_inside_the_simulator` |
| Determinism | `test_session_is_deterministic_under_a_seed` (the homework's test); `test_determinism_holds_for_a_bot_that_trades_and_the_path_seed_matters` |

**What the tests run.** The tests run trader_1's real code: the models, `FinaleBrain`, `FinaleBot.execute`, `FinaleRiskManager` and `team/risk.py`. The finale preset sends no `on_tick` order, so the guard tests that need one use `Scripted`. It replaces only `strategy()`, and only the guard is tested through it.

**Do the tests constrain behaviour?** `scripts/hw9_mutation_check_wk.py` breaks the code 14 ways, one at a time (`artifacts/wk/mutation_check.txt`). It checks these behaviours:
- the guard runs first;
- the grant is excluded;
- a trip latches the risk layer;
- the books-ready gate;
- strategy errors;
- `allow` is applied;
- in-flight orders count, twice;
- the session stop flattens;
- the kill file cannot clear an automatic trip;
- the finale loop checks the switch;
- stale, one-sided and stale-venue-mark books are refused.

**All 14 breaks are caught.**

**Finding.** `SimSession(seed=…)` seeds only the global `random` module. The price path comes from `random.Random(f"{symbol}:{tick}:{FUNDAMENTAL_SEED}")`, so every seed gives the same path and the homework's determinism test cannot fail on the path alone. Our determinism test therefore also shows that the bot's own trades are deterministic, and that changing `FUNDAMENTAL_SEED` changes both the path and the trades.

## 2. Risk guard and kill switch (2 pts)

`ShippedFinaleTraderWK.on_tick` (`team/trader_shipped_wk.py:93`) works in this order:
1. **Books.** It returns `None` until the account is synced.
2. **Guard (line 100).** `RiskGuard.pre_tick` runs **before any signal logic**.
3. **Strategy.** `FinaleTrader.on_tick` runs, unchanged.
4. **Limits.** `RiskGuard.allow` cuts the order to the limits.

The guard is the team's `team/kill_switch.py`, reused without change.

| Limit | Value | Where | Test |
|---|---|---|---|
| Max position per symbol | 200 shares (guard and `team/risk.py`), plus $30k per symbol in `risk.py` | `kill_switch.py:65`, `risk.py:77` | `test_position_cap_cuts_a_buy_to_the_shares_left` |
| Max gross notional | $135,000 | `kill_switch.py:66`, `risk.py:79` | `test_gross_notional_cap_cuts_a_buy` |
| Daily-loss stop | $5,000 on our own fills (guard); −2 % of start net worth (`risk.py`, which also has a −1 % reduce-only soft stop) | `kill_switch.py:222`, `risk.py:511` | `test_daily_loss_trips_flattens_then_stays_stopped_through_a_recovery`, `test_risk_layer_session_hard_stop_kills_flattens_our_fills_not_the_grant_and_latches` |

**What a trip does.**
- **Flatten.** The guard sends one closing order per call until our own fills are flat, and then returns `None` for the rest of the session.
- **Latch.** It also latches `team/risk.py`'s switch with `flatten=True` (source `guard`, line 79). The desk-tell, NEWS and secondary-venue paths all ask that switch before every order (`risk.py:613`), and `_finale_loop` does not even generate actions while it is on (`trader_finale_wk.py:514`).
- **Restart.** Live, the trip writes `sessions/KILL_<seat>` with "flatten" in it, so a restarted process stays stopped.

Tests:
- `test_a_trip_latches_the_risk_layer_and_no_recovery_reset_clears_it`
- `test_async_desk_tell_path_obeys_the_guard`
- `test_async_finale_loop_generates_no_orders_while_killed`
- `test_a_live_trip_writes_the_kill_file_so_a_restart_stays_stopped`

**The trip stays on.** None of these clears it: a price recovery to 2.5×, six hours passing, a P&L recovery, a stable reconnect, a new block, or an operator kill file being created and then removed.

**Pending orders and fills cannot get past the limits.**
- The position and gross room count in-flight orders as well as positions (`risk.py:609`, `:674`): `test_pending_orders_and_fills_count_against_the_position_cap`.
- A second sell sent while the first is in flight is not treated as reducing a position: `test_a_pending_sell_is_not_counted_twice_as_reducing_in_reduce_only`.
- Reducing risk is never blocked: `test_reducing_risk_is_never_blocked_by_a_limit`.

**Granted inventory.** A finale seat opens holding a grant. The guard measures the daily loss on our own fills: positions minus the opening book, valued at a constant opening value (`OwnFills`, line 51). It never sells the grant, as `team/risk.py` never does.

A raw-equity guard would trip on a market move and then dump the grant. On Dec 6 the seat's net worth rose by $7,757 while our own fills lost $2,869. Test: `test_granted_inventory_is_not_strategy_pnl`.

**Automatic kill vs. the scripted operator drill.**
- **Automatic** (this guard, `risk.py`'s session stop, the reject-rate kill): nothing re-arms it automatically.
- **Operator drill** (the demo kit's kill / re-arm, `scripts/finale_ctl.sh`): a human touches the kill file and later removes it. `risk.py:483` re-arms only a kill whose source is `human` and whose reason is that file.

Tests: `test_operator_drill_kill_is_cleared_by_removing_the_kill_file` against `test_a_trip_latches_…`. Live on Dec 6, the automatic reject-rate kill fired at 12:12:42 and held until an operator restarted the bot with a fix (`docs/wk/FINALE_LIVE_trader1_20261206.md`).

## 3. CI (part of 2 pts)

`.github/workflows/checks.yml` runs on every push and pull request. It has:
- `pip install -r requirements.txt pytest-cov`;
- `PYTHONPATH=engine:. python -m pytest tests/ -q --cov=team --cov-report=term --cov-fail-under=70`;
- `PYTHONPATH=engine:. python -m sim.session`;
- `make test && make sim`;
- `ruff check` on the HW 9 files (`ruff` is in `requirements.txt`);
- a check that every bot imports.

This branch adds trader_1's new files to the lint and import steps.

**Develop baseline** · run [48946441321](https://github.com/WingKei67/2026Autumn-6/actions/runs/48946441321) on `785b235`. All steps passed, with `Required test coverage of 70% reached. Total coverage: 76.82%` and 1,106 passed (`artifacts/wk/gitflow/ci_runs.txt`; screenshot of an earlier green run: `docs/hw9_ci_green.png`).

**Trader 1 feature evidence** · The original local logs record these results.
- coverage of `team/` is **77 %** (13,703 statements, 3,139 missed);
- `trader_shipped_wk.py` 88 %, `trader_finale_wk.py` 79 %, `finale_wk.py` 99 %, `risk.py` 93 %;
- smoke run, `make test` (1,178 passed), `make sim` and `ruff` all pass (`artifacts/wk/ci_local_*.txt`, `make_test.txt`, `make_sim.txt`).

[PR #8](https://github.com/WingKei67/2026Autumn-6/pull/8) passed both [push CI](https://github.com/WingKei67/2026Autumn-6/actions/runs/49044088962) and [PR CI](https://github.com/WingKei67/2026Autumn-6/actions/runs/49044092299) at `78dd9da`. The push job reports 1,178 passed, 8 skipped and 77.09% coverage. The package's Git-flow record identifies the later release revision and its own checks.

## 4. Integrated offline run (2 pts)

`PYTHONPATH=engine:. python scripts/hw9_integrated_run_wk.py` runs the homework's call verbatim:
- `SimSession().run(n_ticks=2000, seed=7, strategies=[("my_finale_bot", as_signal_fn(MyBot()))], symbols=["AAPL","NVDA","TSLA"])`, with `MyBot = ShippedFinaleTraderWK`;
- then `print_summary`, `to_csv` and `plot_pnl`.

Outputs, in `artifacts/wk/`: `finale_session.csv`, `finale_equity.csv`, `finale_summary.txt` (the summary, the P&L plot, the configuration and the commit), `finale_metrics.md`, `finale_run.json`. They are under `artifacts/wk/` because `artifacts/finale_session.csv` is trader_3's run.

| Metric | Result |
|---|---|
| Total return | +0.0000 % ($100,000.00 → $100,000.00) |
| Volatility of returns | 0.000000 % per 60-tick snapshot (population std) |
| Sharpe-like ratio | undefined: vol = 0. Defined as (mean snapshot return − rf) / vol, rf = 1.200e-4 |
| Maximum drawdown | 0.0000 % |
| Official season score | **−1.0000** (`exchange.scoring.score_equity` on 35 snapshots) |
| Turnover | 0.0000× (0 fills) |
| Taker fees paid | $0.0000 |
| Maker rebates earned | $0.0000 |

**Honest reading.**
- **Why the path is flat.** The finale preset trades only house-desk tells and NEWS headlines (`FINALE_BASE=0`, so `on_tick` sends no order). `SimSession` produces neither, so the bot sent no order in 6,000 `on_tick` calls. The guard never fired and nothing raised.
- **Why the score is −1.** A flat path scores −1 because `score_equity` charges the risk-free drift over a volatility floor of the same size; a do-nothing bot scores the same.
- **We did not change the bot to make it trade.** That would be a different bot.
- **The metric code is tested on a session that trades** (`tests/wk/test_hw9_metrics_wk.py`):
  - the fees reconcile with the exchange's ledger;
  - every order is a taker, at half of 0.1 % of notional;
  - the drawdown, volatility and score definitions match `exchange/scoring.py`.
- **Live evidence on Dec 6** (from the seat's own tapes, not the simulator):
  - connected 90.0 %;
  - desk moments: 342 at 75 % right;
  - news reactions: 41 at 83 %;
  - our own fills lost $2,869;
  - taker fees $231.47, maker rebates $0, on $347,086 traded.
- **Held out** (`research/phase5/results/`): the tells are 84.5 % right on 8,191 moments, but a round trip that crosses the spread both ways nets −2.6 bp even at zero fees. The news model is 89.9 % right when it trades.
- **Grant vs. strategy.** The seat's +$7,757 net-worth gain is not strategy profit: our own fills lost $2,869, so the gain came from the granted inventory.

### Supplementary exchange exercise · Trader 1

`scripts/hw9_events_wk.py` uses the local finale driver's desk identity, low-fee venue, NEWS broadcast and operator drill. The course's `HeadlessArena` runs `ExchangeServer` in memory with scripted liquidity and events. The real `FinaleBot` receives exchange frames and routes its IOC orders through the matching engine. The standalone test needs neither the live server nor the held-out parquet files.

| Trigger | Trader 1 execution | Taker fee |
|---|---|---:|
| House desk buys 3 AAPL | Buy 1 AAPL at $220.05 | $0.110025 |
| AMD raises guidance | Buy 5 AMD at $165.05 | $0.412625 |
| Operator requests flatten | Sell 1 AAPL at $219.95 | $0.109975 |
| Operator requests flatten | Sell 5 AMD at $164.95 | $0.412375 |

Four acknowledgements and four fills produced −$0.60 gross, $1.045 taker fees, $0 maker rebates and **−$1.645 net**. Cash ended at $99,998.355. The risk book, fill arithmetic and exchange ledger agree. The kill switch blocked new risk. All own positions closed, the opening grant remained intact and no resting orders remained. The exchange passed its cash, volume and position checks at shutdown. See `artifacts/wk/supplementary_events.json`. This operator drill is separate from the automatic loss tests in section 2.

### Supplementary team evidence · Trader 3

Yiran's `team/trader_shipped.py` sends a heartbeat order. Its separate seed-7 run filled one share, ended at $100,000.45 and scored about −0.999. Its trade CSV, equity CSV and table live directly under `artifacts/`. Trader 1's required results live in `artifacts/wk/`. The two accounts are reported independently. See also `tests/test_trader_shipped.py`, `tests/test_kill_switch.py` and `tests/test_spread_gate.py`.

## 5. Run-book (1 pt) and Git flow (part of 2 pts)

**Run-book:** `docs/wk/RUNBOOK_wk.md`. It covers A, "my bot disconnected", and B, "the book disappeared / the price went stale", each as symptom → diagnosis → action → recovery. Each failure has regression tests in `tests/wk/test_runbook_wk.py` (6 for A, 4 for B).

**Git flow, team-wide** (`artifacts/wk/gitflow/`, captured from a fresh clone and `gh`):

| Item | Evidence | Status |
|---|---|---|
| `main` and `develop` protected | Ruleset 29338713 on `refs/heads/main` and `refs/heads/develop`: no deletion, no force push, a PR with 2 approvals. `main` also has branch protection (2 approvals, admins included). | done |
| Feature → `develop` through a PR, using the template | [PR #2](https://github.com/WingKei67/2026Autumn-6/pull/2), spread gate, What / Why / How tested / Rollback | done |
| Red then green CI on the same PR | [red 48916386906](https://github.com/WingKei67/2026Autumn-6/actions/runs/48916386906) (`da01f28`, tests first) → [green 48916570705](https://github.com/WingKei67/2026Autumn-6/actions/runs/48916570705) (`de84cfe`) | done |
| Approval by a teammate who is not the author | Author yirans7; approved by SevvvenLi (and WingKei67) | done |
| Flag OFF by default, with a test that the OFF path is unchanged | `SHIP_SPREAD_GATE_BPS`, `tests/test_spread_gate.py` | done |

**Release and hotfix.** SevvvenLi and zhuoyan-ma approved each PR below. The [changelog](https://github.com/WingKei67/2026Autumn-6/blob/v1.1.1/CHANGELOG.md) covers both annotated tags.

| Step | Reviewed PR | Result | Checks |
|---|---|---|---|
| MINOR | [#10](https://github.com/WingKei67/2026Autumn-6/pull/10) | [v1.1.0](https://github.com/WingKei67/2026Autumn-6/tree/v1.1.0) on main at `1e6ee74` | [main](https://github.com/WingKei67/2026Autumn-6/actions/runs/49055333692) |
| PATCH | [#12](https://github.com/WingKei67/2026Autumn-6/pull/12) | [v1.1.1](https://github.com/WingKei67/2026Autumn-6/tree/v1.1.1) on main at `58346d9` | [PR](https://github.com/WingKei67/2026Autumn-6/actions/runs/49056284430), [main](https://github.com/WingKei67/2026Autumn-6/actions/runs/49056953666), [tag](https://github.com/WingKei67/2026Autumn-6/actions/runs/49056985934) |
| Back-merge | [#13](https://github.com/WingKei67/2026Autumn-6/pull/13) | Squash into develop at `5edbb8d` | [PR](https://github.com/WingKei67/2026Autumn-6/actions/runs/49057023687), [develop](https://github.com/WingKei67/2026Autumn-6/actions/runs/49057266637) |

The release kept the four October files from `fc80668` together in `legacy_fc80668/` at `d657e07`. The hotfix branched from `1e6ee74`. Directory-only rules exposed symlinks named `.venv` and `venv` as untracked. [The regression](https://github.com/WingKei67/2026Autumn-6/blob/v1.1.1/tests/test_venv_ignore.py) failed with the original rules and passed after `75ce8b1`. It also checks nested directories and a similarly named file that should stay visible. PATCH CI recorded 1,180 passes, 8 skips and 77.09% team coverage.

The reviewed merge [`ed34691`](https://github.com/WingKei67/2026Autumn-6/commit/ed34691) joined develop at `a872542` and the tagged PATCH at `58346d9`. GitHub squashed #13. `git diff --exit-code ed34691 5edbb8d` verifies that the entire trees match. The only differences between the release and that develop snapshot are the team's newer postmortem and Trader 4's S9 evidence. Trading code, models and the mandatory experiment are unchanged.

trader_1's own PR, [#5](https://github.com/WingKei67/2026Autumn-6/pull/5), was approved by yirans7 and zhuoyan-ma; its CI was green with no red run. History is reported as it is: PR #1 was merged before review and reverted (`62ed1e4`), then resubmitted as #2.
