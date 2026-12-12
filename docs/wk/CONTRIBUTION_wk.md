# Yao Zhao (GitHub `WingKei67`) — individual contribution, Phase 5

Seat **`6_rings_trader_1`**. Every claim below points to code, a test, a commit or a results file. Labels:
**[LIVE]** our own tapes of the Dec 6 finale · **[REPLAY]** the real bot on held-out recorded data ·
**[SIM]** offline simulator · **[RECON]** team reconstruction from tapes (not the official score) ·
**[EST]** our estimate of the unpublished Part A scorer.

## 1. What I own, and where it is

| component | files (develop names) | provenance |
|---|---|---|
| trader_1 **finale bot** (ran live Dec 6) | `team/finale_wk.py` (tell/news/futures logic, pure Python), `team/trader_finale_wk.py` (execution, `FinaleRiskManager`), `team/models/*.json` | commits `82ec5e3` … `61593a3` (release, tag `finale-2026-12-06`) … `3c1927e`, `76628a6` (live hotfixes); renamed from `team/finale.py` / `team/trader_finale.py` in this branch's rename commit (`git log --follow team/trader_finale_wk.py`) |
| finale research | `research/phase5/desk_tells.py`, `news_sentiment.py`, `replay_finale.py`, `research/phase5/results/` | same history |
| finale ops, rehearsal, demo | `scripts/finale_ctl.sh` (start/stop/kill/flatten/rearm/reset, one-bot guard), `scripts/finale_monitor.py`, `scripts/finale_e2e.py`, `scripts/finale_rehearsal.py`, `make demo-wk`, `docs/wk/` | same history |
| live scoring evidence | `scripts/finale_wk_news_score.py`, `scripts/finale_wk_desk_score.py`, `docs/wk/FINALE_LIVE_trader1_20261206.md`, `docs/wk/evidence/` | written live Dec 6 |
| **Trader 1**, the season strategy | `team/trader_wk.py` + `team/{event2,inventory_risk,ledger,risk}_wk.py`; tests `tests/wk/` | `team/trader.py` at `ee28a88` (tag `trader1-production-week7-20261113`), 16 of my commits Oct 24 – Nov 13 |

**Not mine, used as dependencies:**
- **Yiran Shao:** `team/trader_w4.py` … `trader_w10.py`, `team/risk.py` (the risk layer my `FinaleRiskManager` subclasses, unchanged), `team/decision_log.py` and `team/ledger.py`. Yiran's own trader_3 finale bot is `team/trader_finale.py`, with `team/finale_tells.py` and `team/finale_news.py`.
- **Jiacheng Li:** the Phase 1 survivable base of Trader 1 (`75ee1ce`) and its parent `week2/week02_alpha_bot.py`.
- **`team/trader.py` on develop:** Yiran's (`4b2c949`), untouched.
- **`team/trader_3.py`:** no such file exists in the repo. The "finale bot" on develop is `team/trader_finale.py`, and it belongs to trader_3.

## 2. Strategy (from the code)

**The finale bot** (`team/finale_wk.py`) was built for the Part A score, not for profit.
* **Desk tells:** prints are grouped per venue/symbol/side over 0.15 s. Small desk groups (total ≤ 8) are tells. By size: 3 and 6 mean the same side, 4 and 5 mean the opposite side, and 1, 2, 7 and 8 are ignored. The bot sends a 1-share IOC on that venue within 1.5 s. It crosses the spread where the taker fee is ≤ 15 bp; elsewhere it places a "touch" order at our own side.
* **News:** the company name is masked, then a template table is used, backed by a lexicon + logistic ensemble that must agree or the bot abstains. Duplicate headlines are dropped, at most 12 orders a minute are sent, and desk orders on a headline's symbol are paused for 60 s.
* **ARENA-10:** flat. `FinaleRiskManager` refuses any futures order that would open or grow a position.
* **Risk:** every order goes through Yiran's `team/risk.py`:
  * per-symbol, gross and net caps;
  * session soft and hard stops, plus position stops;
  * halts, the LULD collar and reject storms;
  * a kill file checked at the send boundary.

  `FinaleRiskManager` adds three checks:
  * a secondary-venue order needs that venue's own fresh mark;
  * a `PRICE_BAND` reject pauses that venue and symbol;
  * one-sided books are valued at the venue's own price.

**Trader 1** (`team/trader_wk.py`) is event-driven.
* **The parent strategy** (Jiacheng's) rides positive calendar events and fades negative ones.
* **My additions:**
  * SHOCK events turned into the same plans;
  * a guarantee to react within 20 ticks;
  * reject-free execution: IOC only, one order in flight, a per-seat cap;
  * IPO bids at the top of the range;
  * inventory provenance (grant / IPO / legacy / strategy lots) with policy stops;
  * gated event shorts;
  * own books with resync and reconciliation, and reconnect with backoff.
* **The edge it seeks:** post-event drift and overshoot.
* **Failure modes:**
  * no trading in quiet markets;
  * the edge is small next to the inventory's market moves;
  * halt traps on shorts (documented in `research/A5_SHORT_AND_LIMITS_AUDIT.md` at `ee28a88`).

## 3. Results

| claim | number | label / source |
|---|---|---|
| Tell rule out of sample (sessions 140–199; trained on 0–139) | **84.5 %** (6,923/8,191; CI 83.7–85.3 %). 5-fold CV by session 84.7 % ± 0.5 %. Shuffled-label control 50.4 % | [REPLAY] `research/phase5/results/desk_tells.json` |
| w9_starter baselines, same label | follow the tell 49.6 % · fade 50.4 % · 10-tick momentum 47.1 % | same file; the starter's own definitions |
| Tell economics | mean move 13.3 bp against an 8.0 bp half-spread, so **−2.6 bp per round trip even at zero fee** | same file: a scoring signal, not a profit signal |
| News, unseen templates (grouped split; 5-fold grouped CV) | 89.9 % right on traded (125/139), coverage 54.5 % of 255 directional, 0/65 neutral traded; CV mean 82.4 % (worst fold 69.1 %) | [REPLAY] `news_sentiment.json`; definitions in `docs/wk/ML_NEWS_EVAL_wk.md` |
| News replay (320 test-split headlines through the real bot) | 226 of 255 directional traded, 0 of 65 neutral; decision + send p50 167 µs. The shipped model was fitted on all 1,000 rows, so this checks the live path, **not** accuracy | [REPLAY] `replay_finale.json` |
| Live desk (Dec 6) | primary 119 moments at 76 % · all venues 342 at 75 % (down from 84.5 % OOS) | [LIVE][EST] `docs/wk/FINALE_LIVE_trader1_20261206.md` |
| Live news | 41 of 98 directional headlines reacted (ACKed), 34 right (82.9 %); primary 16 of 32 (14 right); 0/36 neutral traded; reaction p50 31 ms (n = 43) | [LIVE][EST] same |
| Live uptime / liquidation / futures | 90.0 % connected / none / 0 ARENA-10 orders | [LIVE] same |
| Live P&L | session P&L (own fills) **−$2,833**; soft stop hit 13:50; auto-kill 12:12–12:26 | [LIVE] same |
| Trader 1, season | desk P&L +$3.6k to +$15.7k per block, worst DD 1.8 %, "mostly granted inventory" | [RECON] `POSTMORTEM.md` §2 (team table) |
| Trader 1, strategy vs doing nothing | +$1,232 per run vs a cash control (30 dev seeds, a tuning pool, not out of sample) | [SIM] `research/PROGRESS.md` at `ee28a88` |

**What I cannot claim:**
* the official Part A score;
* a strategy-only P&L for the production week 7–8 configuration (the paired study covered research variants, not the NG150 production workers);
* any profit from the tells.

## 4. Rubric audit (my part)

| item | grade | evidence / gap |
|---|---|---|
| correctness and robustness | PARTIAL | The release `61593a3` had a real defect: the LULD collar was anchored to the primary, which caused the live kill. Fixed and tested live (`3c1927e`, `76628a6`). One gap remains open: SSR shorts in the desk and news paths |
| readable code, type hints, docstrings | PASS / PARTIAL | `finale_wk` is typed and documented; `trader_wk` is one 1,800-line module |
| strategy / execution / risk separated | PASS / PARTIAL | finale: logic in `finale_wk`, orders in `trader_finale_wk`, risk in `team/risk.py`; Trader 1 mixes them |
| reproducible | PASS online; offline only with a prebuilt wheelhouse | online: `make install && make test && make sim`. Offline, a **prebuilt, platform-compatible wheelhouse is required**: `make wheelhouse` on a matching online machine, then `make install-offline`; `make test` and `make sim` then pass with network blocked (§5). Plain `make install` on an unprepared offline machine fails (exit 2). `make finale-wk-replay` and `make demo-wk` need the course data |
| meaningful tests and edge cases | PASS | all 174 original Trader 1 cases accounted for (`docs/wk/TRADER1_TESTS_wk.md`: 168 pass, 6 visible skips with a reason); 69 finale tests (stale/missing/NaN marks, hollow book AMD @ 147.97, one-sided book, restore, kill and flatten); 168 ported Trader 1 tests + 5 integration-boundary tests (`tests/wk/`) |
| clean git history | PARTIAL | the finale history is kept by SHA; Trader 1's history and the tags are local only until pushed |
| no secrets | PASS | `git log --all -- .env` is empty; the diff scan found no tokens |
| strategy intuition | PASS | §2 |
| risk-adjusted analysis | PASS | seat-level drawdown ($2,330 / 0.37 % seat; $2,939 own-fill), exposure (−$78k own shorts vs +$105k account), 1-minute P&L variability, costs (6.7 bp, $231 fees), per-symbol and per-headline failure attribution (`docs/wk/FINALE_LIVE_trader1_20261206.md`). The negative own-fill P&L is reported and explained, not hidden. Team-level season results are kept separate |
| machine learning | PASS | `docs/wk/ML_NEWS_EVAL_wk.md`: features, label, split by session, leakage checks, OOS 84.5 % against the w9_starter baselines (49.6 % / 47.1 %), coverage, live 75 % |
| news sentiment | PASS | same file: grouped (unseen-template) split, accuracy on traded vs coverage vs all-directional, 0 neutral traded, live 34/41 with p50 31 ms reaction |
| replay evidence | PASS (scope noted) | `make finale-wk-replay` on 60 held-out sessions. The live tape replayed through `scripts/replay_session.py` (12:47–12:58, primary): 76/76 live desk decisions and 2/2 news decisions reproduced. Not a replay of the course's own recording, which isn't local |
| postmortem section | PASS | trader_1 slots (+47 words). Measured at 3 pages (pandoc → Chrome PDF, Letter); the team draft has ~50 words of room left |
| demo segment | PARTIAL | `docs/wk/DEMO_SEGMENT_wk.md` is ready; not yet recorded |

## 5. Verification run on this branch (2026-12-11, macOS, Python 3.11, fresh `git clone`, new venv)

| command | with network | **network blocked** (`sandbox-exec`: no outbound except localhost) |
|---|---|---|
| `make install` | exit 0 | **exit 2**: pip needs an index. This is expected; use the next row |
| `make install-offline WHEELHOUSE=<dir>` (`make wheelhouse` once, online: 60 wheels, 134 MB) | — | **exit 0** |
| `make test` | 895 passed, 7 skipped, exit 0 | **894 passed, 8 skipped, exit 0** |
| `make sim` | exit 0 | **exit 0** |
| CI gate `pytest tests/ --cov=team --cov-fail-under=70` | 79.76 % | 79.76 % |
| CI import step + `ruff` on the listed files | ok / all checks passed | — |
| `make finale-wk-replay` (course data in `../phase5_data`) | exit 0, 82 s; identical to the committed results except the latency timings | — |
| Trader 1's original suite at `ee28a88` | 573 passed, 3 skipped (16/16 in `test_trader1_exit_e2e.py`) | — |

* **Skips:** 6 are the Trader 1 replays (`docs/wk/TRADER1_TESTS_wk.md`). The others are the course's smoke checks that need the internet by design:
  * `tests/test_smoke.py:251`: live arena connect, needs `EXCHANGE_URL`;
  * `:215`: a yfinance price, which skips only when the network is blocked.
* **Wheelhouse platform:** it is platform-specific. Build it on the same OS, CPU and Python as the offline machine. It is git-ignored, never committed.

## 6. What failed, and what I'd change (ranked by expected impact)

1. **Size the limits to the seat, not the strategy.** The $100k net cap sat below the granted inventory, so buys were impossible. That cost the positive news headlines and turned the bot into a seller with growing strategy shorts.
2. **Anchor every venue check to that venue's own data.** The LULD collar and the marks both fell back to the primary, which caused the kill and the false stops. I'd fail closed by default and test it against real multi-venue tapes before release.
3. **Restart without amnesia.** Restore risk state from the tapes as a built-in feature (done live as `3c1927e`), and wait for in-flight orders before stopping: one fill landed after the stop, on no tape.
4. **Handle SSR in the desk and news paths.** Cap a sell to the shares held while a symbol is under the short-sale rule.
5. **Measure session stops on the account, or hedge-adjusted.** Stops on our own fills alone fired while the account as a whole was hedged.

> Note on dates. The graded finale block B8 is **Sunday Dec 6, 2026**, per the course dashboard copied into
> `docs/ops/official_leaderboard.txt`: "B8 Finale Dec 6 (re-run of Thu Dec 3)". Thursday Dec 3 was the original date. There is no
> trader_1 tape, log or decision file from Dec 3 anywhere in our records; every trader_1 finale number here is from Dec 6. Nothing here claims that code written after Dec 6 ran live. Code ran live only at `61593a3`, `3c1927e` and `76628a6`.
