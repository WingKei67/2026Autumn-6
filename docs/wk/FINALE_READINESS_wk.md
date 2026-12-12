# Phase 5 Part A — finale readiness (Sunday Dec 6, 2026, 11:00 am – 2:00 pm CT)

> **Renamed 2026-12-11.** This document was written before and during the Dec 6 finale, when the trader_1 finale bot
> lived in `team/trader_finale.py` / `team/finale.py` and its targets were `make finale` / `make demo`. Names below
> use the new `*_wk` files and targets; the code and the recorded results are unchanged (commits `61593a3`,
> `3c1927e`, `76628a6`). `team/trader_finale.py` on develop is Yiran Shao's trader_3 bot, not this one.


Candidate: **`3da5a9f`** on `phase5/finale` (worktree `six-rings-phase5`). Later commits (`09fbacf` monitor,
`3ff2832` demo) change no bot code: `git diff 3da5a9f HEAD -- team engine` is empty. Nothing is pushed.
Live connection is NOT started; it needs the operator's explicit go (section 6).

## 1. Schedule and venue (verified sources)

* Ed #148 (staff, pinned, Dec 4 2:43 pm): make-up finale **Sun Dec 6, 11:00 am – 2:00 pm CT**, online, "same venue and
  connection settings, same scenario and rules, 180 minutes with a short pre-open before 11:00 am"; ≥ 80 % connected;
  graded on the better of Thursday and Sunday; "start it a few minutes before 11:00 am CT and check that it is on the
  leaderboard".
* Canvas "The finale: what your bot must do" (Thursday version): the block's structure is block start → +20 s switch to
  the Finale scenario (pre-open, calendar published) → +10:00 opening auction (cross in 15 ticks) → tick 0 at +10:15 →
  t900 AAPL earnings, t2400 econ print, t3600 TSLA earnings, t5000 MSFT dividend, t7200 NVDA earnings, t8400 econ,
  t9500 AAPL dividend → 12-tick closing cross at the end; uptime counts from the open. For Sunday this maps to
  11:00:00 / 11:00:20 / 11:10:00 / 11:10:15 … 14:00:00 (**inferred** from "same scenario").
* Venue: `EXCHANGE_URL` = `wss://feed.algoarena-st.duckdns.org` (from the team `.env`, host only; token never printed).
  Secondary venues come from the public `https://algoarena-st.duckdns.org/api/venues` at start-up (read 00:57 CT:
  primary 8765 taker **400 bp**; 3-sigma 8773 6 bp; STT_11 8767 7 bp; Group 8 8770 8 bp; 2026Autumn 3 8769 9 bp) — the
  bot connects to the two cheapest (8773, 8767) plus the primary. The bot reads each venue's FEE_SCHEDULE live.

## 2. What the bot does in the finale (team/trader_finale_wk.py on team/trader_w10.py)

* Desk tells: every public print with `house_desk` on any connected venue is grouped per (venue, symbol, side, 0.15 s);
  a group of size ≤ 8 is a tell; size 3/6 → same direction, 4/5 → opposite, 1/2/7/8 → no order. One 1-share IOC on the
  tell's venue within 1.5 s: it crosses (`take`) where the taker fee ≤ 15 bp, otherwise it is a `touch` IOC at our own
  side of our last snapshot. No desk order on a stock for 60 s after a headline on it.
* NEWS: `session_event NEWS` → template table, else lexicon + logistic agreement; neutral/unsure → no order; duplicates
  (id or text) dropped; ≤ 12/min. 5-share `take` where taker ≤ 25 bp (closed after 75 s), else a 1-share `touch` IOC.
* ARENA-10: deliberately flat — the risk gate refuses any futures order that is not reducing.
* Off in the finale preset: week-7 base strategy, week-8 lead-lag links, calendar-event trades, IPO bids.
* Every order passes `team/risk.py` (limits 200 sh / $30k per symbol, $135k gross, 900 sh, $100k net; position stop
  3 %; session soft stop −1 % → reduce-only; hard stop −2 % → kill + flatten; halts/LULD/SSR; reject-storm and
  reject-rate kill; disconnect kill after 30 s) and the kill file, which is read **inside** each check (send boundary).

## 3. Evidence on the candidate (all re-run on `3da5a9f`)

| check | result | file |
|---|---|---|
| full test suite | **564 passed, 1 skipped** (skip = template live smoke) | `research/phase5/results/pytest_final.txt` |
| desk rule out of sample (research) | 84.5 % on 8,191 scored moments, sessions 140–199 (CI 83.7–85.3 %); 5-fold session CV 84.7 ± 0.5 %; worst session 77.5 %; baselines follow 50.0 / fade 50.4 / momentum 47.1 %; shuffled-label control 50.4 % | `results/desk_tells.json` |
| desk, the real bot on 60 held-out sessions | **8,191 moments, 84.52 %**, 136.5 moments / 50-min session, 21,459 orders, 0 late, 0 risk/quota drops, 35 skipped (one-sided book), 0 ARENA-10 | `results/replay_finale.json` |
| news model (practice set) | unseen templates (grouped 5-fold): 82.4 % correct, 58.5 % coverage, 0 % neutral traded; seen templates: 99.9 %, 99 %, 0 % | `results/news_sentiment.json` |
| news, the real bot (held-out headlines) | 226/226 directional correct, 0/65 neutral traded, decision + send 0.17 ms p50 | `results/replay_finale.json` |
| two-venue end-to-end, 12 min, real local exchange | see section 4 | `results/e2e_12min/e2e.json` |
| three-hour end-to-end, run 1 | section 4c | `results/e2e_3h_run1/` |
| three-hour end-to-end, run 2 (desk stand-in as a house account) | section 4d | `results/e2e_3h_run2/` |
| operator drill (start/stop/kill/flatten/rearm/reset/restart) on the release tag | section 6b | `results/ops_drill/` |

## 4. Two-venue end-to-end on the real local exchange (12 min, `3da5a9f`)

Primary in-process + secondary exchange process, broker, desk stand-ins replaying held-out sessions, NEWS with
duplicates, dynamic fees, drills. Scored from the two venues' own recordings.

* Connectivity: connected during pre-open; primary uptime 99.9 %; forced primary disconnect → back in 0.71 s; secondary
  venue killed and restarted (at a new fee) → reconnected, trading resumed.
* Orders: 116 accepted (primary 63, secondary 53), 41 fills; rejects: 1 × `SYMBOL_HALTED` during the flash crash
  (treated as a halt, no retry); 0 orders accepted after the kill file.
* Desk (accepted orders): primary 15/18 = 83 %, secondary 15/17 = 88 %. (Fills only: 4/4 and 6/6.)
* News (accepted orders): 32/32 directional correct, 0/9 neutral traded, reaction 0.225 s p50 / 0.245 s p95;
  3 duplicate headlines → no second order. (Fills only: 6/6.)
* Fees: the bot followed every announced fee: `touch` while a venue announced 200 bp, `take` after it announced
  5–15 bp. Touch IOC fill rate: **0/52 on the primary, 0/22 on the secondary**.
* Futures: 0 ARENA-10 orders, 0 fills, no margin or liquidation events.
* Money: fees $67.71, session P&L −$43.98, max drawdown $118.90. No tracebacks, no critical lines, finale loop alive.

## 4c. Three-hour two-venue run 1 (01:13–04:13 CT, bot code `3da5a9f`)

* Uptime 100 % on the primary; forced primary disconnect → back in 1.02 s; secondary venue killed and restarted
  (5 bp → 200 bp) → reconnected. 0 tracebacks, 0 critical lines, finale loop alive for 3 h.
* 779 accepted orders (primary 325, secondary 454), 534 fills; rejects: 20 × `SSR_RESTRICTED` (the venue's short-sale
  brake after the flash crash; excluded from the reject-rate kill, no retry storm); 0 orders accepted after the kill.
* Desk (accepted orders): secondary 115/133 = 86.5 %, primary 28/38 = 73.7 % (small sample: see the limitation below).
  Fills only: secondary 98/112 = 87.5 %, primary 2/4.
* News (accepted orders): 229/231 directional correct (99.1 %), 2/65 neutral headlines had an order of ours in their
  window (3.1 %; an earlier headline's exit), reaction 0.227 s p50 / 0.252 s p95; 21 duplicates → no second order.
* Futures: 0 ARENA-10 orders and fills. Our account: no margin call, no liquidation. Fees $379.25; session P&L +$290.63;
  max drawdown $905.14.
* Harness limitation: the stand-in desk traded as an ordinary seat and was force-liquidated by the venues (primary at
  tick 586, secondary ~10 min after its restart), so desk tells stopped there; the two LIQUIDATION events are
  `house_desk`'s (checked in the venue recordings). Run 2 (in progress) makes the stand-in a house account.

## 4d. Three-hour two-venue run 2 (04:53–07:53 CT, release bot code)

* Uptime 100 %; primary reconnect 0.92 s; secondary venue killed/restarted; 0 tracebacks, 0 critical, loop alive.
* 958 accepted orders (primary 371, secondary 587), 399 fills; rejects 8 × `SSR_RESTRICTED`; 0 orders accepted after
  the kill.
* Desk over the full 3 h (accepted orders): primary 115/137 = 83.9 %, secondary 145/175 = 82.9 %; fills only, secondary
  89/105 = 84.8 %.
* News: 62/62 directional traded correct, 0/65 neutral traded, reaction 0.232 s p50; 247 headlines got a view but
  825 order attempts (desk + news) were skipped for lack of a two-sided book — the house-account stand-in swept the
  local broker's small quotes (a local liquidity artifact; the bot never sends without a two-sided book).
* Futures: 0 ARENA-10 orders/fills; no margin or liquidation event for anyone. Fees $147.16; session P&L −$249.32;
  max drawdown $289.48. 208 risk blocks were a per-symbol reduce-only window after a position stop (NFLX on the
  secondary), as designed.

## 4b. Demo workflow (Part B) — verified from a clean checkout

`git clone` of `phase5/finale` into an empty folder, fresh Python 3.11 venv: `make install` (exit 0), `make test`
(564 passed, 1 skipped), `make sim` (exit 0), then `make demo-wk` (exit 0) with `make demo-wk-monitor` snapshots. Run 3
(`research/phase5/results/demo_verification/`): kill-with-flatten while trading → 3 flatten orders, our primary fills
closed (sell 5 NVDA, sell 1 AMZN), 15 desk/news attempts refused by the kill switch, only flatten orders accepted while
killed; kill file removed → reset; flash crash → LULD / reduce-only blocks; desk 13/15 and 6/7 (accepted orders),
news 12/12 with 0/4 neutral traded, P&L +$195, max drawdown $74.5, fees $57.5, 0 ARENA-10, no tracebacks. Runs 1–2
showed, by design, that a flatten waits for a halt to end and for the re-entry check after the resume, and that the
risk layer does not cross to flatten on a dear (200 bp) venue — documented, not changed on tournament day.

## 5. Grading semantics — what is verified and what is not

* Verified (course source): the venue's recording writes every `order_ack` and `order_reject` (owner-only, tagged with
  the team) next to the public prints, "so the tape shows what each team ATTEMPTED … the graded live-readiness bars
  need exactly that difference" (`engine/exchange/server.py`, `_record_owner_copy`). The Canvas rules speak of the
  "direction of your net orders in the few ticks after each tell" and "your net order side on that stock between the
  headline and the move"; "quoting both sides evenly counts as no view".
* **UNVERIFIED**: the scorer itself (`scripts/live_readiness.py`) is not published, so whether a non-marketable IOC
  that is acknowledged and expires counts as an order, and the exact tick windows, are not known. Mitigation: on the
  cheap venues the desk and news orders are real trades (fills), on the 400 bp primary they are touch IOCs. Both
  readings were measured (section 4): accepted-order and fill-only hit rates both clear 65 %; with fills only, the
  desk count relies on the cheap venues (136 moments / 50 min per venue in the replay → ~490 per venue in 3 h if the
  house desk runs there — also UNVERIFIED for student venues).
* Venue scope: tells and headlines are traded on the venue that printed them (the desk runs on every venue, and
  "headlines differ from venue to venue").

## 6. Deployment (operator; nothing here has been run live)

Release: tag `finale-2026-12-06` (see the end of this file for its commit and hashes). Its bot code is byte-identical
to the certified `3da5a9f`; it adds the monitor, the demo, the operator script and the evidence.

Set-up (~10:15 CT):
```bash
cd /Users/castorzhao/Desktop/FINM_33500/six-rings-phase5
git switch --detach finale-2026-12-06 && git status --short -- team engine scripts     # must print nothing
source .venv/bin/activate && PYTHONPATH=engine:. python -m pytest tests/ -q            # 564 passed, 1 skipped
cp ../2026Autumn-6-fresh/.env . && git check-ignore .env                               # team token, never committed
scripts/finale_ctl.sh bots                                                             # must print nothing
```
Start (~10:45 CT; the bot sends nothing before continuous trading):
```bash
SEAT=<seat id> scripts/finale_ctl.sh start
```
Monitor (read-only):
```bash
SEAT=<seat id> scripts/finale_ctl.sh status
python scripts/finale_monitor.py --team <seat id>
```
Kill switch (files under `sessions/` in this folder; read every ~1 s and before every order):
```bash
SEAT=<seat id> scripts/finale_ctl.sh kill       # no new orders (latched)
SEAT=<seat id> scripts/finale_ctl.sh flatten    # no new orders + close what our fills opened (upgrades a kill)
SEAT=<seat id> scripts/finale_ctl.sh rearm      # removes the KILL file: re-arms ONLY a kill-file kill
SEAT=<seat id> scripts/finale_ctl.sh reset      # re-arms ANY kill (hard stop, reject rate) - check the cause first
```
Rewriting an existing KILL file has no effect while killed; `flatten` writes the file and a RESET so the bot resets
and re-kills with flatten in one pass. A flatten never goes into a halt or before a resumed symbol's re-entry check,
and does not cross on a dear (> threshold) venue: there the position is frozen reduce-only.

Stop / recovery:
```bash
SEAT=<seat id> scripts/finale_ctl.sh stop       # SIGINT (logs and tapes flushed) -> TERM -> KILL; verifies the seat is gone
SEAT=<seat id> scripts/finale_ctl.sh start      # same command to restart; positions/cash come from the venue first
```
A KILL file left in `sessions/` makes the restarted bot start killed (the script warns). Do not switch code mid-block.

After 14:00: `SEAT=<seat id> scripts/finale_ctl.sh stop`, then copy `sessions/decisions_<seat>_*.jsonl`,
`sessions/live_<seat>_*.jsonl` and `sessions/finale_console_<seat>_*.log` to `research/phase5/results/finale_live/`, and
download the venue's posted market tape.

### 6b. Operator drill on the release tag (offline, local exchange, `results/ops_drill/`)

start refused while another trader bot ran (and for a duplicate seat); start with the override wrote the bot's own
pid; `kill` → KILL SWITCH ON; rewriting the KILL file with "flatten" → no effect (as documented); `flatten` →
OFF (reset file) then ON (flatten) in the same second; `rearm` → OFF; a 40 s exchange outage → automatic kill after
30 s, unaffected by `rearm`, cleared after 30 s stable; `stop` → SIGINT, "Trader stopped", tapes and logs flushed, no
process and no caffeinate left; restart + stop clean.

### Risk accounting (what the limits do and do not cap)

The −1 % session soft stop is a trigger, not a loss cap: after it fires the bot sends no new risk-increasing order, but
losses can still come from (1) inventory already held — the soft stop does not flatten; per-position stops (−3 %,
≥ $25) flatten single positions on cheap venues and freeze them reduce-only on dear ones; (2) IOCs already in flight
(≤ 4-message burst per venue, 1–5 shares each); (3) gaps and halts — a flatten waits for the resume and the re-entry
check; (4) fees on closing orders. The −2 % hard stop kills and flattens with the same caveats. Hard limits bound the
worst case (per symbol 200 sh / $30k, gross $135k / 900 sh, net $100k); in the offline runs the finale's own exposure
stayed at a few thousand dollars gross and the drawdown at $75–119 per 8–12 minutes.

## 7. Remaining risks

1. The grader's exact rule for counting orders (section 5) — UNVERIFIED.
2. Whether student venues run the house desk — UNVERIFIED; the primary carries tells in any case.
3. The seat id the grader credits for the team — operator to confirm (Week 8 production ran `6_rings_trader_1`).
4. The session soft stop (−1 %) is strict: if P&L falls through it, no new desk/news orders for the rest of the block
   (capital protection over scoring, by design); it is not a loss cap (see Risk accounting).
5. Live headline wording may differ from the practice templates: unseen-template accuracy is 82 % (worst fold 69 %).
6. A teammate's bot on another seat of the team at the same time would share the team's order quota.

7. Known limitation (not changed on finale day): a news exit decides by the sign of the venue position, which includes
   the venue's granted inventory. On a venue with grants a news sell is not bought back, and an exit can sell granted
   shares; this converts granted long inventory to cash (run 1: primary −160 shares, included in its +$290 P&L) and
   never shorts beyond the grant.

## 8. Release fingerprints

* Tag `finale-2026-12-06` = commit `61593a31cb30d81db75352d61818f1132594d2bf`; bot code trees identical to `3da5a9f`:
  `team/` `5cc1935c108518c678e696fac7e898879af5ecf6`, `engine/` `cea045a197f94d07d68dcda8c843d97eb74bd56d`.
* `team/models/desk_tell_v1.json` 1b85217716bba1d66a3c332ded82517daa72d0ba81d759b4e160923d058c0cd1
* `team/models/news_v1.json` 5cc4760e92e545194188b51e0bd350029e2d202174b9543e163616e5ae81579b
* `team/trader_finale_wk.py` f0a4af22d9085bdc166c01f200dbe8b1a1406e45609d00f47a6aca6788e4d7b0
* `team/finale_wk.py` 37be3a58ef902ba252c0bbb81e5a1d313b46b62b93fe660c7adc2f3554bad630
* `team/risk.py` c5c5c4a7c4c2dc4a7df5f5ed1edec8cfe6ad6b7aefcd250ba0ff075c3167b08a
* `scripts/finale_ctl.sh` cc4fa70f5e9f11a206a4dcff08dd6b9df2062fc9c4a412459e2e4bddc5a61bff
* `scripts/finale_monitor.py` 4d1ab30218d9d5a8d26c6df029a29eaf0dc1711ecd84245f9f57b654c0171d61
* config fingerprint (finale + risk defaults) 2bf59efbd5052daa; Python 3.11, numpy 2.4.6, pandas 2.3.3,
  pydantic 2.14.4, websockets 15.0.1.
