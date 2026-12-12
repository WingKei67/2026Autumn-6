# Phase 5 recorded demo — Team Six Rings (8–10 minutes)

> **Renamed 2026-12-11.** This document was written before and during the Dec 6 finale, when the trader_1 finale bot
> lived in `team/trader_finale.py` / `team/finale.py` and its targets were `make finale` / `make demo`. Names below
> use the new `*_wk` files and targets; the code and the recorded results are unchanged (commits `61593a3`,
> `3c1927e`, `76628a6`). `team/trader_finale.py` on develop is Yiran Shao's trader_3 bot, not this one.


**What is on screen is the real program.** `make demo-wk` runs, on 127.0.0.1 only: the course exchange
(`exchange.server`, week-10 finale scenario) twice — a primary and a secondary venue — the template broker, two
house-desk stand-ins that replay held-out week-9 sessions (real tell sizes, sides and timing), a NEWS feed of
held-out practice headlines, and our finale bot (`team/trader_finale_wk.py`, the same code as the finale candidate).
Every timeline line is read back from the bot's own decision log; the dashboard reads the bot's tapes. Nothing
is scripted to "succeed": orders, ACKs, fills, fees, blocks and positions come from the exchange.

It never touches the hosted arena: the script strips `ARENA_*`/`EXCHANGE_*` from the environment, asserts every
URL is localhost, uses its own ports (8931/8932), its own seat (`demo_finale`) and its own folder (`demo/out/`).
Do **not** run it on the machine that runs the live bot during a graded block (CPU).

## 0. Before recording (once, ~10 min)

```bash
cd six-rings-phase5                      # clean checkout of the season tag / phase5/finale
make install                             # requirements.txt (incl. duckdb, pyarrow, scikit-learn)
make test                                # 564 passed, 1 skipped
# course data (not in git): Canvas -> Week 9 -> week09_history.zip and finale_headlines_practice.csv
mkdir -p ../phase5_data && unzip -q week09_history.zip -d ../phase5_data && cp finale_headlines_practice.csv ../phase5_data/
```
Rehearse once end to end (`make demo-wk` + `make demo-wk-monitor`); a full run takes about 9 minutes.

Screen: two terminals side by side, font 15–16 pt, dark theme. Left: **timeline** (`make demo-wk`). Right:
**dashboard** (`make demo-wk-monitor`). Record with macOS Cmd-Shift-5 ("Record Entire Screen", microphone on) or a
Zoom call with all four on camera, shared screen, cloud/local recording.

## 1. Timeline (start recording, then type `make demo-wk` at 0:00)

Clock = time since `make demo-wk` (8-minute scenario + summary). The drill times are fixed by the script.

| clock | on screen (left: timeline / right: dashboard) | speaker |
|---|---|---|
| 0:00 | `DRIVER primary … venue2 … bot TEAM_ID=demo_finale started`; `BOT START team=demo_finale code=<sha>` | **Yao** |
| 0:05 | `DRIVER session opened`; `EVENT AUCTION_RESULT`, `EVENT SESSION_OPEN` | Yao |
| 0:10 | `DRIVER primary fee 200 bp, venue2 5 bp`; `EVENT FEE_SCHEDULE …` | Yao → **Yiran** |
| 0:20–2:20 | `DESK … tell 3B -> BUY 1 AMD @ … [take]` on venue2, `[touch]` on the primary; `FILL …`; `NEWS NFLX: '…' -> SELL (template 1.00)` / `-> NONE (abstain)`; dashboard: acks, fills, fees, positions | Yiran |
| 2:24 | `DRIVER venue2 process killed`; dashboard: `VENUE DOWN` alarm | Yiran |
| 2:29 | `DRIVER venue2 restarted at 200 bp`; venue2 orders switch to `[touch]` | Yiran → **Yao** |
| 2:30–3:30 | desk/news decisions continue; dashboard `[ESTIMATE] desk_moments_by_venue` fills in | Yao |
| 3:36 | `DRIVER primary dropped the bot's socket; bot back in ~1 s` | Yao → **Zhuoyan** |
| 4:24 | `DRIVER primary fee cut to 15 bp`: primary orders switch to `[take]` | Zhuoyan |
| 4:58 | `DRIVER KILL FILE touched (with flatten)`; `RISK BLOCK … kill switch`; flatten `FILL …` lines (the gate closes what our fills opened); dashboard `ALARMS: KILL SWITCH ON`, positions go flat | Zhuoyan |
| 6:00 | `DRIVER kill file removed: the risk layer resets, trading resumes` | Zhuoyan |
| 6:24 | `DRIVER flash_crash shock`; `EVENT SHOCK`, `EVENT TRADING_HALT …`, `RISK BLOCK … halted / reduce-only / LULD collar` | Zhuoyan → **Jiacheng** |
| 8:00 | `DRIVER session closed`; the JSON summary prints (scores, fees, P&L, drawdown, drills) | Jiacheng |
| 8:10–9:30 | Jiacheng walks the summary and the evidence files; closing | Jiacheng |

## 2. What each of us says (each person explains what they built — from the git history)

**Yao Zhao — the thesis and the finale skills (0:00–0:20, 2:30–3:36).** "The finale scores four things from the
venue's recording: staying connected, ARENA-10 within margin or flat, the house desk's tells, and the news tape.
We learned the desk's hidden rule from the course's 200-session history: the tell's size carries it — 3 and 6
announce the same direction, 4 and 5 the opposite. Trained on sessions 0–139, tested on 140–199: 84.5 % on 8,191
moments, against about 50 % for the follow, fade and momentum baselines. The news model is a template table plus a
lexicon/logistic ensemble: 82 % on templates it never saw, and it trades none of the neutral headlines. Here the
bot reacts in about 165 ms from the tell's first print." (Built: Trader 1, the Phase 3 risk repair, the HW8 ML
pipeline, `team/finale_wk.py`, `team/trader_finale_wk.py`, the replay and this demo.)

**Yiran Shao — the production bot under it (0:10–2:29).** "The finale bot is a thin layer on our Week 10 trader:
multi-venue connections with their own backoff, fee-aware routing from each venue's FEE_SCHEDULE, the structured
decision log you see on the left, and CI. Watch the mode: 5 bp venue -> `[take]`, 200 bp -> `[touch]` (an IOC at
our own side of the book). When venue2 dies, the bot keeps trading the primary and reconnects by itself." (Built:
`team/trader_w4`–`trader_w10.py`, `team/decision_log.py`, `scripts/monitor.py`, OPS.md, the CI workflow.)

**Zhuoyan Ma — the risk layer (3:36–7:00).** "Every order — strategy, desk, news, exit — passes `team/risk.py`
first: share and dollar limits, stops, halts and re-entry, reject storms, and a latched kill switch. On the flash
crash the venue halts symbols and the gate refuses them, no retries. The ARENA-10 policy is flat: the gate refuses
any futures order that is not reducing. The kill file: the very next order is refused, and with `flatten` the gate
closes what our fills opened — you see the positions go to zero on the right; removing the file resets it. A flatten
never goes into a halt: it waits for the resume and the re-entry check." (Built: the Phase 3 risk layer
and its tests, RISK.md, RISK_EVIDENCE.md, Session 6 evidence, week 6–7 trader fixes.)

**Jiacheng Li — evidence and results (8:00–9:30).** "The summary is scored from the two venues' tapes — accepted
orders and fills separately, because the grader reads the recording. It shows the desk and news hit rates, every
order acknowledged, zero ARENA-10 orders, zero orders after the kill except the flatten, and the fees and P&L. The
research follows the backtesting rules we set in Phase 2: split by session, held-out data opened once, baselines
next to every number. Next steps …" (Built: the Phase 1 survivable bot, the Phase 2 backtester and BACKTEST.md,
the risk-aware broker.)

## 3. Evidence each run leaves (keep it for the postmortem)

`demo/out/latest/`: `timeline.txt` (everything printed), `e2e.json` (the scored summary), `decisions_demo_finale_*.jsonl`
(the bot's log), `live_demo_finale_*.jsonl` (the bot's tapes), `primary/` and `venue2/` (the venues' own recordings),
`bot.log`, `broker.log`, `venue2.log`. Copy the folder before the next run (`make demo-wk` empties it).
Deterministic inputs: desk sessions 150.. (primary) and 160.. (venue2), headline order `--seed 7`, scenario
`season/week10.json`; exchange prices are the engine's own and may differ slightly run to run.

## 4. If something goes wrong while recording

* A step looks wrong or a process hangs: **Ctrl-C** in the left terminal (stops the driver, the venues, the broker
  and the bot together), then check nothing is left on the demo ports: `lsof -ti tcp:8931,8932` (kill those PIDs
  only). Restart with `make demo-wk`; cut the recording at the restart.
* `Address already in use`: something still listens on 8931/8932 — see above; or run `make demo-wk` with
  `--port` changed in the Makefile (`DEMO` ports only; never 8765).
* The dashboard is empty: it starts showing once the bot's first log lines exist (a few seconds); check
  `DEMO_OUT` is the same in both terminals.
* No time to re-run: show the saved evidence instead — `cat demo/out/<saved>/timeline.txt` and
  `python scripts/finale_monitor.py --dir demo/out/<saved> --team demo_finale --once`.

## 5. Status

The demo workflow is verified from a clean checkout (see docs/wk/FINALE_READINESS_wk.md, "Demo"). **The video itself
is not recorded yet**: all four of us must record our sections; the link goes here once it is uploaded and checked.

Video link: _TODO after recording_
