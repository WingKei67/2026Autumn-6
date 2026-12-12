# Recording kit — Yao Zhao's demo segment (one take, about 2:00)

Everything on screen is the real trader_1 finale bot (`team/trader_finale_wk.py`, the code that ran live on Dec 6),
running against a **local simulation on 127.0.0.1**:
- two course exchanges;
- a house-desk stand-in replaying held-out week-9 history;
- a NEWS feed of held-out practice headlines.

It never connects to the hosted arena and needs no `.env` or token. Say "local simulation" on camera, never "live".

## Before recording (about 5 minutes)

- [ ] Terminal font 15–16 pt, dark theme. Close notifications and Slack.
- [ ] **Left terminal (T1)** and **right terminal (T2)** side by side, both in the repo, both run:
  ```bash
  cd /Users/castorzhao/Desktop/FINM_33500/six-rings-wk
  source .venv/bin/activate && export PYTHONPATH=engine:.
  ```
- [ ] Checks, in T1:
  ```bash
  git log -1 --oneline                    # the PR branch head
  ls ../phase5_data                       # finale_headlines_practice.csv  week09_history/
  lsof -ti tcp:8931,8932                  # must print NOTHING (demo ports free)
  ```
- [ ] One full rehearsal, about 95 s:
  - T1: `DEMO_MINUTES=1.2 make demo-wk`
  - then T2: `make demo-wk-monitor`. Stop it with Ctrl-C after the run.
- [ ] Warm the test once: `pytest tests/test_finale_wk.py -k amd_14797 -q` (prints `1 passed`).
- [ ] `clear` in both terminals.
- [ ] **Pre-type, don't press Enter:**
  - T1: `DEMO_MINUTES=1.2 make demo-wk`
  - T2: `make demo-wk-monitor`
- [ ] Optional: `team/finale_wk.py` open in an editor behind the terminals, at the module docstring, point 1.
- [ ] Start the screen recording (Cmd-Shift-5, "Record Entire Screen", microphone on).

## Commands during the take (in this order)

| when | where | command |
|---|---|---|
| 0:00 | T1 | press Enter: `DEMO_MINUTES=1.2 make demo-wk` |
| 0:03 | T2 | press Enter: `make demo-wk-monitor` |
| ≈ 1:36, after the JSON summary prints | T1 | `pytest tests/test_finale_wk.py -k amd_14797 -q` (0.7 s) |

These are the drill times measured in the dry runs (clock from pressing Enter in T1):
- desk and news lines from ≈ 0:15;
- venue outage ≈ 0:28;
- **kill switch ≈ 1:00**, re-armed ≈ 1:09;
- **flash crash ≈ 1:13**;
- **reduce-only refusal ≈ 1:19**;
- summary ≈ 1:35.

## Script (≈ 270 words; read at a normal pace; the cues are what appears on screen)

**[0:00, press Enter in T1, then T2]**
"I'm Yao Zhao, and I owned trader_1: our seat's season strategy and the finale bot that traded it live on December 6th. This is a local simulation on my laptop, not the real exchange: two venues, a stand-in for the house desk replaying held-out history, a news feed, and the exact bot code that ran live."

**[≈ 0:15, `DESK … tell 4B -> SELL 1 … [take]` lines]**
"The desk-tell model is a rule fitted on 140 sessions of history. The size of the desk's small order announces its next large one: sizes 3 and 6 mean the same direction, 4 and 5 the opposite. On 60 held-out sessions it is right 84.5 percent of the time, over 8,191 moments, where the starter baselines are a coin flip. Each tell becomes a one-share order: it crosses the spread on the cheap venue, and on the expensive one it is priced at our own side so it doesn't pay the fee."

**[≈ 0:40, a `NEWS … -> SELL` line]**
"Headlines go through a template table and a logistic model that must agree, or the bot abstains. On templates it has never seen it is 82 to 90 percent right on what it trades, and it trades no neutral headlines."

**[≈ 1:00, `KILL FILE touched`; T2 shows `"killed": true`]**
"This is the operator kill switch: no new orders leave the bot until it is re-armed."

**[≈ 1:13, `SHOCK: Flash crash`, then `RISK BLOCK … reduce-only`]**
"A flash crash: the venue halts symbols, and the risk layer refuses to add risk. On the right are positions per venue, fees, session P&L, drawdown, and ARENA-10 futures held flat at zero."

**[≈ 1:36, type the pytest command → `1 passed`]**
"Live on December 6th, by our own tapes, trader_1 was 90 percent connected with no liquidation: 342 desk moments at 75 percent, and 41 news reactions at 83 percent. The failure: at 12:12 the bot killed itself. It checked a secondary venue's price against the primary's reference, so a stale AMD bid was sent and rejected six times in a minute. This test replays that exact book; it is now refused locally. We hot-fixed it live and rebuilt the risk state from our tapes. The lesson: check every venue against its own data, and size the limits to the inventory you actually hold."

**[≈ 2:00, stop]**

## Where each number comes from (for questions)

| statement | source |
|---|---|
| 84.5 % on 8,191 held-out moments; baselines 49.6 % / 47.1 % | `research/phase5/results/desk_tells.json`, `docs/wk/ML_NEWS_EVAL_wk.md` |
| News 82–90 %, 0 neutral traded | `research/phase5/results/news_sentiment.json` (grouped CV mean 82.4 %, test 89.9 %) |
| 90 % connected, 342 at 75 %, 41 at 83 %, the 12:12 kill | `docs/wk/FINALE_LIVE_trader1_20261206.md`; estimates from our tapes, not official grades |
| The AMD 147.97 test | `tests/test_finale_wk.py::test_amd_14797_hollow_book_is_refused_locally_not_sent` |

The demo's own P&L is a few dollars, and it differs run to run because the simulated exchange's prices do. Don't quote it.

## If something goes wrong mid-take

- **A process hangs:** Ctrl-C in T1 (it stops the venues, broker and bot), then `lsof -ti tcp:8931,8932` and kill only those PIDs. Restart the take.
- **"Address already in use":** something still holds 8931/8932. Do the step above.
- **No time to re-run:** show the saved run instead. `make demo-wk` keeps its output in `demo/out/latest/` until the next run:
  - `cat demo/out/latest/timeline.txt`
  - `python scripts/finale_monitor.py --dir demo/out/latest --team demo_finale --once`

## Dry runs (2026-12-11, this branch)

| run | wall time | exit | what appeared |
|---|---|---|---|
| 1 | 95 s | 0 | 13 desk decisions; venue outage and reconnect; kill switch on/off; flash crash; 6 halts; a reduce-only refusal; the JSON summary with positions, fees, session P&L and drawdown |
| 2 | 95 s | 0 | the same timeline: kill at +60 s, re-arm +69 s, shock +73 s, reduce-only refusal +79 s, end +95 s |

The dashboard showed connection, kill state, equity, desk and news counts, latency, ACKs, fills, fees, exposure by venue, ARENA-10 = 0 and no alarms. `pytest … -k amd_14797`: 1 passed in 0.7 s.
