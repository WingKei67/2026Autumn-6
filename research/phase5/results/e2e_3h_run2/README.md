# Three-hour two-venue run 2 (bot code = release finale-2026-12-06 / 3da5a9f), 04:53-07:53 CT, Dec 6

Harness: run 1's, with the stand-in desk as a house account (HOUSE_TEAM_IDS) and our-team-only liquidation counting.
Kept on disk (not in git): decisions log, the bot's tapes, primary/ and venue2/ recordings, broker/venue logs.
Note: as a house account the stand-in sweeps the template broker's small quotes; books were often one-sided and the bot
refused to send without a two-sided book (no_quote 825 over desk + news). That is why fewer headlines were traded than
in run 1; every one traded was right.

`bot.log` (the bot's console, ~1 MB) is also kept on disk, not in git: the evidence bundle's `rehearsal_logs/`. The results above are in `e2e.json`.
