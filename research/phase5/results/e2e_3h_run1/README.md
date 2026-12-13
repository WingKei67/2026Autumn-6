# Three-hour two-venue run 1 (bot code 3da5a9f = release finale-2026-12-06), 01:13-04:13 CT, Dec 6

Kept on disk (not in git, ~250 MB): decisions_e2e_finale_20261206_011306.jsonl, live_e2e_finale_*.jsonl (the bot's
tapes), primary/ and venue2/ (the venues' recordings), broker.log, venue2.log.

Harness limitation found in this run: the stand-in house desk traded as an ordinary seat and the venues
force-liquidated it (primary at tick 586, venue2 ~10 min after its restart): from then on no desk tells reached that
venue. The two LIQUIDATION events in e2e.json are house_desk's, not ours (venue recordings checked). Run 2 makes the
stand-in a house account (HOUSE_TEAM_IDS) and counts only our team's margin/liquidation events.

`bot.log` (the bot's console, ~1 MB) is also kept on disk, not in git: the evidence bundle's `rehearsal_logs/`. The results above are in `e2e.json`.
