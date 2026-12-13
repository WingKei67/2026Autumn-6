# Recording kit: Jiacheng Li's demo segment (trader_2, one take, about 2:15)

What is on screen:
- The real seat-2 finale bot, `team/trader_2.py` → `team/seat2/finale.py`. This is the code that traded on Dec 6.
- It runs against the same **local simulation on 127.0.0.1** as trader_1's segment:
  - two course exchanges;
  - the template broker;
  - a house-desk stand-in replaying held-out week-9 sessions;
  - a NEWS feed of held-out practice headlines;
  - scripted drills: a venue outage, a dropped socket, fee changes, and a flash crash.
- It never connects to the hosted arena and needs no `.env` or token. Say "local simulation" on camera, never "live".

## Before recording (about 5 minutes)

- [ ] Terminal font 15–16 pt, dark theme. Close notifications and chat apps.
- [ ] Two terminals side by side, **T1 left (narrow)** and **T2 right (wide)**. In both, from the repo root:
  ```bash
  source .venv/bin/activate && export PYTHONPATH=engine:.
  export WEEK9_HISTORY=<path>/week09_history HEADLINES=<path>/finale_headlines_practice.csv
  ```
- [ ] Check in T1: `lsof -ti tcp:8941,8942` must print nothing (the demo ports are free).
- [ ] One rehearsal, about 2 minutes:
  - T1: `DEMO_MINUTES=1.5 make demo-t2`
  - T2: `make demo-t2-log`
  - Stop T2 with Ctrl-C when T1 is done.
- [ ] `clear` in both terminals.
- [ ] **Pre-type, don't press Enter:**
  - T1: `DEMO_MINUTES=1.5 make demo-t2`
  - T2: `make demo-t2-log`
- [ ] Have `docs/ops/s9_tells_trader2.txt` open in an editor tab for the last 20 seconds.
- [ ] Start the screen recording: Cmd-Shift-5, "Record Entire Screen", microphone on.

## Timeline

Measured in the dry run on Dec 12; the clock starts when you press Enter in T1. The desk sessions are fixed and the headline order is seeded (`--seed 7`), so the run repeats closely.

| ≈ time | T2 shows (seat 2's own log) | T1 shows (the drill driver) |
|---|---|---|
| 0:00 | press Enter in T1, then in T2 | data loads |
| 0:10 | `FINALE rule follow [3, 6] fade [4, 5]`, `CONNECT #1 … on primary` and `on 8942`, `FEES primary: taker 200 bp` | session opened, fees set |
| 0:21 | `NEWS … META score -0.93 → sell` 'Regulators open investigation…' | |
| 0:27 | `TELL NVDA desk sell 4 → FADE buy`, then `FILL primary buy 1 NVDA` | |
| 0:36 | `NEWS … AAPL score +0.94 → buy` | |
| 0:40 | `BOOKS · net_worth … · matches exchange` + the position table | |
| 0:48 | `DISCONNECT … 8942`, `RECONNECT` | venue2 killed |
| 0:51 | `NEWS … META score +0.00 → no trade` (dividend unchanged) | |
| 0:53 | `CONNECT #2 … on 8942`, `FEES 8942: taker 200 bp` | venue2 restarted at 200 bp |
| 1:01 | `DISCONNECT`, `CONNECT #2 … on primary` (back in 0.6 s) | primary dropped the socket |
| 1:10 | `FEES primary: taker 15 bp` | fee cut |
| 1:18 | `TELL NFLX desk buy 5 → FADE sell` + FILL | |
| 1:24 | | flash crash injected |
| 1:35 | **`HALT AMD / INTC / AAPL for 300 s … — nothing is sent`** (red) | |
| 1:54 | | session closed (JSON summary) |
| 1:55 | switch to `docs/ops/s9_tells_trader2.txt` | |

## Script (about 290 spoken words, about 2:00 at 150 words a minute; the cues are what appears on screen)

**[0:00, press Enter in T1, then T2]**
"I'm Jiacheng Li. I owned trader_2. This is a local simulation on my laptop, not the course exchange. It has two venues, a house desk replaying held-out history, a news feed, and the exact bot that traded our seat on December 6th."

**[≈ 0:10, CONNECT and FEES lines]**
"The bot connects to both venues and reads each one's fee schedule. Fees decide the size. At 200 basis points it sends one share: enough to show a view, but it doesn't pay to trade."

**[≈ 0:21, the NEWS → sell line]**
"News: a TF-IDF and logistic-regression model trained on the practice headlines scores each headline in under a millisecond. Regulators investigating Meta scores minus 0.93, so the bot sells."

**[≈ 0:27, TELL … → FADE buy, then FILL]**
"The desk's tells: the size of the desk's small order announces its next large one. Sizes 3 and 6, follow; 4 and 5, fade. I learned that rule from 140 week-9 sessions, and it was right 84 percent of the time on 60 unseen sessions. Here a 4-share sell, so we buy, and the fill comes back."

**[≈ 0:40, the BOOKS table]**
"This is my P&L and position view. The bot keeps its own books from fills and checks them against the exchange: 'matches exchange'."

**[≈ 0:48 – 1:01, DISCONNECT / RECONNECT]**
"One venue dies, then the primary drops our socket. The bot reconnects on its own, under a second on the primary."

**[≈ 0:51, the 'no trade' headline]**
"A dividend-unchanged headline has no direction, so it doesn't trade."

**[≈ 1:35, the red HALT lines]**
"Flash crash: the venue halts AMD, Intel and Apple, and the risk layer stops sending on them. Nothing goes out until they resume."

**[≈ 1:55, switch to docs/ops/s9_tells_trader2.txt]**
"Live on December 6th:
- one connection for the whole block, and ARENA-10 kept flat;
- news traded with the tone on 36 of 36 headlines;
- tells right 69.7 percent over 89 scored moments, scored against the course recording.

The lesson: 400 basis points of fees on those one-share orders cost more than the block lost. The score credit was real, and so was the bill."

## After recording

- Trim the start and end. Upload the clip where the team collects segments, and share it so the instructor can view it.
- The run leaves `demo/out/t2/`. It is in `.gitignore`; do not commit it.
