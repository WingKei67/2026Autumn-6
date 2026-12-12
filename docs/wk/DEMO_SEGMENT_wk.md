> **For recording, use `docs/wk/DEMO_RECORDING_wk.md`:** a one-take, ≈ 2:00 kit with a local simulation, the commands, cues, a checklist and dry-run timings. This file is the shorter evidence-only variant.

# Demo segment — Yao Zhao, trader_1 (≈ 90 s; trims to 60 s by skipping step 3)

**What I show:** the trader_1 finale bot that ran live on Dec 6 (`team/trader_finale_wk.py`). Trader 1, the season
strategy (`team/trader_wk.py`), gets one sentence only: it did not run in the finale. Every number on screen comes
from a file in the repo or from a command run on camera. Before recording, from the repo root:
`source .venv/bin/activate && export PYTHONPATH=engine:.`

| clock | on screen | say (short) |
|---|---|---|
| 0:00 | `team/finale_wk.py`, the module docstring, point 1 (the size rule) | "I owned trader_1. In the finale I traded the house desk's tells and the news tape. The tell's size carries the rule: 3 and 6 mean the same side, 4 and 5 the opposite." |
| 0:15 | `python -c "import json; r=json.load(open('research/phase5/results/replay_finale.json')); print(r['desk']['hit_rate'], r['desk']['scored_moments']); print(r['news']['neutral_traded_rate'])"` → `0.8452 8191` / `0.0` | "Trained on sessions 0–139 and tested on 140–199, the real bot scores 84.5 % on 8,191 moments. The w9_starter baselines are a coin flip, 49.6 %. It traded none of the neutral headlines." |
| 0:30 | `sed -n 1,20p docs/wk/evidence/finale_live_news_reactions.txt` | **A real live decision:** "11:35:37, primary: 'GOOGL earnings fall by half'. We sold, with a median headline-to-order time of about 30 ms, and GOOGL fell 245 bp in the next minute. Live: 34 of 41 news reactions right, 342 desk moments at 75 %." |
| 0:50 | `pytest tests/test_finale_wk.py -k "amd_14797 or one_sided or restore" -v` (≈ 1 s, all green) | **The risk lesson:** "At 12:12 my bot was auto-killed. Its price check on a secondary venue used the primary's reference, so a stale AMD bid at 147.97 went out and was rejected six times in a minute. This test replays that exact book. The fix checks every venue against its own mark. We restarted with the risk state rebuilt from the tapes, matched to the cent." |
| 1:10 | `sed -n 1,30p docs/wk/FINALE_LIVE_trader1_20261206.md` (the timeline table) | "Two tested hotfixes went live at 12:26 and 12:47. No liquidation, 90 % connected, ARENA-10 flat." |
| 1:20 | — | **Limitation:** "The tells were a scoring signal, not a profit one: after the spread they lose about 2.6 bp per round trip. Our net cap sat below the granted inventory, so the bot could only sell; it ended the session −$2.8k on its own fills. Next time I'd size the limits to the seat." |

**If there is time for a live run** (≈ 3 minutes; course data in `../phase5_data`):
`DEMO_MINUTES=2 make demo-wk`. It starts two local venues, desk stand-ins, a NEWS feed and the real bot, and prints
`DESK … tell 3B -> BUY 1 … [take]` and `NEWS …` lines. A second terminal runs `make demo-wk-monitor`.
It never connects to the hosted arena. The full 4-speaker script is `docs/wk/DEMO_SCRIPT_finale_wk.md`.
