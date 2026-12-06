# Phase 5 Part A — finale readiness (Sunday Dec 6, 2026, 11:00 am – 2:00 pm CT)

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

## 2. What the bot does in the finale (team/trader_finale.py on team/trader_w10.py)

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
| three-hour end-to-end | (filled in when it finishes) | `results/e2e_3h/e2e.json` |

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

## 4b. Demo workflow (Part B) — verified from a clean checkout

`git clone` of `phase5/finale` into an empty folder, fresh Python 3.11 venv: `make install` (exit 0), `make test`
(564 passed, 1 skipped), `make sim` (exit 0), then `make demo` (exit 0) with `make demo-monitor` snapshots. Run 3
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
