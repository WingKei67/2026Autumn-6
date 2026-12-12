# PR: trader_1: integrate season strategy, finale bot, research, replay evidence and Phase 5 documentation

`feature/wk-trader1-finale` → `develop`. Author: Yao Zhao (WingKei67), seat `6_rings_trader_1`.

## What
Seat 1 under the team's conventions: one file per owner (`*_wk`) and one file per seat (`team/trader_<N>.py`).

- **`team/trader_1.py`:** seat 1's entry point, like `team/trader_3.py`. It runs the trader_1 finale bot.
- **`team/trader_finale_wk.py` + `team/finale_wk.py`:** the trader_1 finale bot that ran live on Sun Dec 6 (desk tells, NEWS, ARENA-10 flat).
  - Renamed from `team/trader_finale.py` / `team/finale.py`, the names it had live, so it no longer collides with trader_3's `team/trader_finale.py`.
  - Its own history is merged in, so the live code keeps its SHAs: release `61593a3` (tag `finale-2026-12-06`, local) → hotfixes `3c1927e`, `76628a6`.
  - It differs from `76628a6` only in its docstring, its module name and the `team.finale_wk` import; the models are byte-identical.
  - It runs on Yiran Shao's week-4…10 stack and `team/risk.py`, unchanged.
- **`team/trader_wk.py` + `team/{event2,inventory_risk,ledger,risk}_wk.py`:** Trader 1, the seat's season strategy.
  - Source: `team/trader.py` at `ee28a88` (tag `trader1-production-week7-20261113`, local), with only the imports renamed.
  - It never imports Yiran's `team/risk.py` or `team/ledger.py`.
  - Built on Jiacheng Li's Phase 1 base. His parent `week2/week02_alpha_bot.py` is included unchanged.
- **Research and ops:**
  - `research/phase5/`: tell rule and news model, held-out results;
  - `scripts/finale_ctl.sh` (start / stop / kill / flatten / rearm / reset, with a one-bot guard), the monitor, rehearsal and e2e;
  - `make finale-wk*` and `make demo-wk`;
  - read-only live scoring and evidence scripts; the tape → `replay_session.py` converter and the comparison script.
- **`make wheelhouse` / `make install-offline`.**
- **Docs:** `docs/wk/` (contribution and rubric audit, live record, ML/news evaluation, 174-test accounting, demo segment, this file) and the trader_1 slots in `POSTMORTEM.md`.

## Why
- One file per owner and per seat, so nobody's bot overwrites another's.
- The Dec 6 trader_1 bot, its live hotfixes and its evidence existed only on one laptop.
- Phase 5's demo and postmortem need it reproducible from the repo.

## How tested (fresh `git clone` of this branch, new venv, macOS, Python 3.11, 2026-12-11)

| command | network on | network blocked (`sandbox-exec`, localhost only) |
|---|---|---|
| `make install` | exit 0 | exit 2: needs PyPI |
| `make install-offline WHEELHOUSE=<dir>` | — | exit 0, needs a **prebuilt, platform-compatible** wheelhouse (`make wheelhouse`, 60 wheels / 134 MB) |
| `make test` | 895 passed, 7 skipped | 894 passed, 8 skipped |
| `make sim` | exit 0 | exit 0 |
| coverage gate (`--cov=team --cov-fail-under=70`) | 79.76 % | 79.76 % |
| CI import step + `ruff` on the listed files | pass | — |
| `make finale-wk-replay` (course data) | exit 0, identical results except timing fields | — |

- **Skips:**
  - the 6 Trader 1 end-to-end replays, visible with a reason;
  - the course smoke checks: arena connect, and yfinance (offline only).
- **Trader 1 test accounting:** all 174 original cases are accounted for (`docs/wk/TRADER1_TESTS_wk.md`). 168 pass, and 28 of those were fixed only by restoring the original state-isolation fixture. 6 are skipped because they need the research harness; at `ee28a88` they pass (full original suite: 573 passed / 3 skipped).
- **Secrets and size:** the scan found no tokens, keys, `.env`, tapes or `sessions/` in any pushed commit. Largest file: 172 KB (`demo_verification/timeline.txt`). The two ~1 MB rehearsal console logs were dropped from the unpublished history; their results stay in each run's `e2e.json` and `README`. No production commit hash changed.

## Evidence (labels: [LIVE] our tapes · [REPLAY] · [SIM] · [RECON] team reconstruction)

The live numbers are estimates of the unpublished scorer, not official grades, and they cover seat 6_rings_trader_1 only.

**Held out [REPLAY]:**
- Desk-tell rule 84.5 % (6,923 / 8,191, sessions 140–199) vs the w9_starter baselines: 49.6 % (follow the side) and 47.1 % (10-tick momentum).
- News ensemble on unseen templates: 89.9 % on traded at 54.5 % coverage, 0 / 65 neutral traded.

**Live Dec 6 [LIVE]:**
- 90.0 % connected, no liquidation, 0 ARENA-10 orders.
- Desk: 342 moments at 75 % (primary 119 at 76 %).
- News: 41 of 98 directional headlines reacted, 34 right (primary 16 / 32); 0 / 36 neutral traded; reaction p50 31 ms.
- Seat net worth +$7,757 (incl. inventory), max drawdown $2,330 (0.37 %).
- Own-fill P&L −$2,869, 1-minute sd $131.
- Fees $231 = 6.7 bp of $347k turnover.
- Exposure: −$78k own shorts vs +$105k account longs.

**Live-tape replay through `scripts/replay_session.py` [REPLAY]** (12:47–12:58, primary): all 76 live desk decisions and 2 / 2 news decisions reproduced.

## Limitations (documented, not fixed here; no strategy change in this PR)
- **LULD collar:** the release's collar used the primary's reference on secondary venues. That caused the 12:12 auto-kill; it was fixed live in `3c1927e`.
- **SSR:** short-sale-rule shorts are not handled in the desk and news paths (5 SSR rejects live).
- **Net cap below inventory:** the $100k net cap sat below the granted inventory, so the seat could mostly only sell.
- **Course recording:** we do not have the course's own Dec 6 market recording.
  - **@yirans7**, could you share `session_week10_20261206_171016_market.jsonl.gz`, the one `docs/ops/s9_replay_summary.txt` used? I'd add a trader_1 replay with `scripts/replay_session.py`.
- **Offline install:** needs a prebuilt, platform-compatible wheelhouse.

## Release compatibility
- **Additive:**
  - new files only under `team/`, `tests/`, `scripts/`, `research/phase5/` and `docs/wk/`;
  - appended `Makefile` targets; one `requirements.txt` line (`scikit-learn`); `.gitignore` additions.
- **Small shared edits:** a `CHANGELOG.md` [Unreleased] entry, and two CI list lines next to PR #4's (import and lint of `team.trader_1`, `team.trader_finale_wk`, `team.trader_wk`).
- **Unchanged:** the default `TRADER_MODULE ?= team.trader_finale`, and every teammate's file.
- **`release/1.1.0` / `hotfix/1.1.1`:** no conflict expected; neither exists yet.

## Team-level items still open (not part of this PR)
- the demo video, with all four of us;
- the other desks' `POSTMORTEM.md` TODOs, within 3 pages: about 50 words of room are left in the measured rendering;
- `develop` → `main`, the `season` tag and the Canvas submission;
- confirming with the course that B8 = Sun Dec 6 (the dashboard says "re-run of Thu Dec 3").

## Rollback
Revert the merge commit. Nothing on develop imports the new files.
