# HW 9: shipping the finale bot (trader_3, team 6 Rings)

The bot we ran in the finale is `team/trader_finale.py`. HW 9 ships it as `team/trader_shipped.py`: the same strategy, with a kill switch at the top of `on_tick`. Run it with `make trader TRADER_MODULE=team.trader_shipped BOT=6_rings_trader_3`. Its behaviour is identical to the finale bot until a limit binds (`test_shipped_and_finale_bots_trade_identically_when_the_guard_is_idle`).

**Unlock level.** The finale bot claims **Level 6 (advanced strategies / ML: a model trained offline, loaded as constants)**. Two offline-fit models drive its trading:
- the news-tone table `team/finale_headlines.json` (195 headline skeletons, built by `scripts/finale_build_news.py`, loaded by `NewsModel` in `team/finale_news.py`);
- the desk-tell rule `rule()` in `team/finale_tells.py` (fit on the week-9 history by `scripts/finale_tells_study.py`; 84 % right out of sample).

Both trade through `FinaleBot.on_news` and `FinaleBot._on_tell` in `team/trader_finale.py`. We do not claim Level 6's stated goal (a positive Sharpe over five sessions): the offline run below does not show it.

## 1. Test suite (3 pts)

The HW 9 tests are 84 tests in three files: `tests/test_kill_switch.py`, `tests/test_trader_shipped.py` and `tests/test_runbook.py`. The doubles they share are in `tests/fakes.py`: `FakeMarket` (two-sided, one-sided, empty, NaN and zero books), `FakePortfolio`, `FakeClock`, and `RecordingWS`, a websocket that records orders and can drop. The whole suite is 639 tests and passes with no network.

| requirement | tests |
|---|---|
| signal math on hand-built inputs | `test_ewma_steps_by_alpha_on_two_sided_books_only`, `test_heartbeat_buys_one_share_of_the_tightest_book_at_its_ask`, `test_heartbeat_probe_is_sold_at_the_bid_after_its_hold` |
| position / P&L accounting | `test_strategy_pnl_is_cash_change_plus_our_shares_at_the_mid`, `test_granted_inventory_is_not_strategy_pnl`, `test_equity_marks_cash_plus_positions_on_last_good_mid`, `test_gross_notional_cap` |
| edge cases | `test_broken_books_return_none_and_never_raise[empty, no-quotes, bid-only, ask-only, nan, zero, mixed]`, `test_insufficient_cash_sends_no_buy[0, 100, nan]`, `test_insufficient_cash_cuts_a_buy`, `test_bad_signals_are_dropped` (NaN, 0 or inf price, 0 or negative qty), `test_a_none_or_nan_strategy_return_is_none`, `test_none_from_on_tick_sends_nothing_in_the_simulator`, `test_strategy_exception_becomes_none` |
| parametrize / fixtures | used throughout: `bot`, `market`, `portfolio`, `guard`, `limits` and `clock` fixtures; 11 parametrized tests |
| async (`@pytest.mark.asyncio`) | `test_async_tell_path_obeys_the_guard[armed, tripped]`, `test_runbook_1_disconnect_kills_after_30s_and_clears_when_stable` |
| failure injection | `test_failure_injection_book_vanishes_then_nan_bot_returns_none`: the books vanish at tick 10, return as NaN at 20, and the accessors raise at 30. `on_tick` returns None every tick, never raises, and does not fake a loss |
| sim integration | `test_integration_shipped_bot_runs_in_the_simulator`, `test_integration_guard_stops_a_losing_bot_inside_the_simulator` |
| determinism | `test_session_is_deterministic_under_a_seed` (the homework's snippet, with `ShippedTrader`) |

**Do the tests constrain behaviour?** We broke the guard on purpose, one change at a time, and re-ran the HW 9 tests. Every break failed at least one test:

| change made to the guard | tests that failed |
|---|---|
| remove the daily-loss trip | 4 |
| remove the position cap | 5 |
| remove the gross cap | 1 |
| remove the stale check | 1 |
| don't latch the risk layer on a trip | 2 |
| narrow the `except` around the strategy | 1 |
| re-arm once the loss recovers | 2 |

## 2. Kill switch (2 pts)

`team/kill_switch.py` defines `RiskGuard`. It is pure Python with an injectable clock. `ShippedTrader.on_tick` calls it **first**:

```python
def on_tick(self, market, portfolio):
    go, sig = self.guard.pre_tick(market, portfolio)     # FIRST: before any signal logic
    if not go:
        return sig                                       # a flatten order, or None
    sig = self.strategy(market, portfolio)               # (a raise -> None)
    if self.risk.killed:
        return None
    return self.guard.allow(sig, market, portfolio)      # cut to the limits
```

**Limits** (each can be set with a `GUARD_*` env var):

| limit | default | basis |
|---|---|---|
| max position per symbol | 200 shares | the same cap as `team/risk.py` |
| max gross notional | $135k | 90 % of the $150k seat rule |
| daily-loss stop | $5,000 | 2 % of a $250k seat |

Only the part of an order that adds risk counts against the limits; reducing risk is never blocked. The guard also cuts a buy to the available cash, drops a signal with a NaN or zero price, and adds no risk on a symbol whose book is not two-sided or whose mid has been stale for more than 60 s.

**The daily-loss stop.** When equity falls to the start equity minus $5,000, the guard trips. It sends one closing order per call, largest position first, until the book is flat. After that it returns None for the rest of the session, and the strategy is never called again.

The trip also latches `team/risk.py`'s kill switch with `flatten=True`. The live bot's other order paths (tells, news, secondary venues) all check that switch, so they stop too. When the bot runs live, the trip also writes the kill file `sessions/KILL_<team>`, so a restarted process stays stopped until a human deletes the file.

**Tests that prove the switch fires and stays fired:**
- `test_daily_loss_trips_flattens_then_stays_stopped`: prices recover to 2.5× and the clock advances hours; the guard still sends nothing.
- `test_guard_runs_before_the_strategy_and_stops_it_for_good`
- `test_integration_guard_stops_a_losing_bot_inside_the_simulator`
- `test_runbook_1_a_guard_trip_survives_the_reconnect`
- `test_runbook_1_a_guard_trip_survives_a_process_restart`
- `test_flatten_gives_up_after_its_tries_and_then_stays_silent`

## 3. CI and coverage (part of 2 pts)

`.github/workflows/checks.yml` runs these steps:
1. `pip install -r requirements.txt pytest-cov`
2. `pytest --cov=team --cov-fail-under=70`
3. `python -m sim.session`, the offline smoke run
4. `make test && make sim`
5. `ruff` on the HW 9 files
6. the bot-import check

**Coverage of `team/`: 78.6 %** locally. The two new modules alone are at 96 % (`kill_switch.py`) and 87 % (`trader_shipped.py`). Green runs on branch `hw9`: [run #41](https://github.com/WingKei67/2026Autumn-6/actions/runs/48236247581) (`bd83eb4`) and [run #42](https://github.com/WingKei67/2026Autumn-6/actions/runs/48236453349) (`82c7a87`). Every step passed: install, pytest with the coverage floor, smoke, `make test`/`make sim`, lint, imports.

![Green CI run #42](hw9_ci_green.png)

`make test` gives 639 passed (`artifacts/make_test.txt`). `make sim` gives the 3,600-tick demo with no network (`artifacts/make_sim.txt`).

## 4. Integrated offline run (2 pts)

`PYTHONPATH=engine:. python scripts/hw9_integrated_run.py` runs the homework's session (2,000 ticks, seed 7, AAPL/NVDA/TSLA) with `ShippedTrader`. It writes these files to `artifacts/`:
- `finale_session.csv` (`to_csv`)
- `finale_summary.txt` (`print_summary` and `plot_pnl`)
- `finale_equity.csv`
- `finale_metrics.md`

| metric | value |
|---|---|
| start → end net worth | $100,000.00 → $100,000.45 |
| total return | +0.00045 % |
| volatility of returns (per tick / per 60-tick snapshot) | 0.000065 % / 0.000455 % |
| Sharpe-like, per snapshot, (mean r − rf) / vol | −26.4 |
| max drawdown | 0.0027 % |
| **season score** (`score_equity` on 35 snapshots) | **−0.999** |
| turnover | 0.0022× ($220.15, 1 fill, 1 share) |
| fees: taker cost / maker rebate earned | $0.110 / $0.000 |

**Honest reading.**
- **Why it barely trades.** The finale bot's edges are the desk tells, the NEWS tape and calendar-event plans. All three need event streams that `SimSession`'s plain price paths do not produce. So the bot's only action is the 1-share heartbeat buy. Its exit never fires offline, because `as_signal_fn` does not deliver `on_fill`.
- **Why the season score is −1.** The sim pays no cash interest, but `score_equity` charges the risk-free rate (1.2e-4 per snapshot) over a volatility floor of the same size. A flat book therefore scores −1.0; a do-nothing bot scores −1.0 too.
- **Why the Sharpe-like number is −26.** It is the same ratio without that floor, divided by a near-zero volatility, so its size means nothing.
- **Fees.** The fee split is all taker: the sim trader only sends market orders, and the sim's flat 0.1 % fee (split 50/50) pays no rebate.
- **What the run shows.** The shipped bot runs end to end, stays inside every limit, does no harm and keeps the guard armed. It does not show an edge. The live evidence for the edges (tells, news follow-through) is in `POSTMORTEM.md` and `docs/ops/`.

## 5. Run-book (1 pt)

`docs/RUNBOOK.md` covers two failures: "my bot disconnected" and "the book disappeared / the price went stale". Each is written as symptom → diagnosis → action, and each has regression tests in `tests/test_runbook.py`.

## 6. Git flow (part of 2 pts)

_TODO, filled in after the steps run:_
- the protection convention, in one line;
- the PR link (feature → develop, with the what / why / how tested / rollback template, a red run then a green run, and a teammate's approval);
- the `git tag -n1` lines (v1.1.0, plus the PATCH hotfix tag);
- the output of `git log --graph --oneline --decorate --all`.

The PR template is `.github/pull_request_template.md`; the changelog is `CHANGELOG.md`.
