# trader_1 in the live finale — Sunday Dec 6, 2026 (11:10:15 – 14:00:17 CT)

Seat `6_rings_trader_1`, owner Yao Zhao. **Source of every number: our own tapes and decision logs of the seat**
(the venue's frames as received, plus the bot's log), analysed read-only during and after the session. The course's
Part A scorer is unpublished, so desk/news counts below are **estimates of it**, not official grades.
The tapes are GB-sized and stay out of git (`sessions/` is ignored); a copy with a SHA-256 manifest is kept locally in
`phase5_finale_evidence_20261206/` (see "Evidence" below).

## What ran, when (actual live history)

| time (CT) | code on the seat | event |
|---|---|---|
| 11:21:40, 11:23:43 | `61593a3` (tag `finale-2026-12-06`) | started (then restarted) by the operator |
| 12:04 – 12:12 | `61593a3` | 13 `PRICE_BAND` rejects, all AMD sells @ 147.97 on feed-8773 |
| 12:12:42 | `61593a3` | **automatic kill** (error rate: 6 rejects / 18 orders in 60 s); connected, no orders |
| 12:25:37 | `3c1927e` (hotfix) | restarted killed, risk books restored from the tapes (199 fills, P&L −$1,260.04 = live), re-armed 12:26:48 |
| 12:47:14 | `76628a6` (hotfix) | restarted killed, 352 fills restored, P&L −$492.04 = recompute, re-armed 12:47:41 |
| 13:50:02 | `76628a6` | session **soft stop** (P&L ≤ −1 % of the $250k default baseline) → reduce-only to the close |
| 14:00:17 | — | SESSION_CLOSED; no hard stop, no liquidation |

**Root cause of the kill (from the tapes):** feed-8773's AMD bid side was 1-share levels; after the house desk's own
3-share sell swept them, the best bid for ~0.5 s was a stale 1-share bid at 147.97 (resting since 11:29:16). Our desk
order took it. The release's LULD collar on secondary venues was anchored to the **primary's** reference ($156.9, lower
bound ~$145.1) instead of the venue's own mark ($163–165, exchange band ≥ $150), so the order left and was rejected.
Fix `3c1927e`: secondary orders need that venue's own fresh `ref_price` (≤ 5 s) and a `PRICE_BAND` reject pauses the
venue/symbol for 60 s. Fix `76628a6`: a one-sided secondary book is valued at the venue's own mark, not the primary's
(the old fallback produced false position stops, e.g. META −15.8 % at 12:30:25, and phantom session losses down to
−$1,147 in a replay of the tapes). Both fixes were tested (failing-before/passing-after) and rehearsed on a local
exchange before going live. **What the fixes did not cover:** SSR — 5 `SSR_RESTRICTED` rejects (AAPL, feed-8767) after
12:54; harmless (excluded from the kill by design) but each cost an order.

## Part A estimates at the close (all three processes combined, each event counted once)

| criterion | primary only | all venues | bar |
|---|---|---|---|
| connected (bot's own connection records) | 90.0 % | — | ≥ 80 % |
| desk moments (desk working order ≥ 9 shares within 0.3–5 s after our order) | 119, 76 % right | 342, 75 % right | ≥ 50 at ≥ 65 % |
| news reactions (unique directional headline, our order ACKed, net side vs 60-s move) | 16 — 14 right, 2 wrong | 41 — 34 right, 6 wrong, 1 flat | ≥ 20 at ≥ 65 % |
| neutral headlines traded (news orders) | 0 / 9 | 0 / 36 (3 had a close-out order in the window) | < 40 % |
| ARENA-10 futures | 0 orders, flat | | flat or within margin |
| liquidation / margin | none; lowest margin ratio 4.62 | | none |

Whether the grader counts secondary venues is not published; on the primary alone news is 16 (< 20). Positive
headlines were refused by our own $100k net cap all session (the seat's granted inventory alone was ~$168k long).

## Risk and P&L (actual)

Source: `docs/wk/evidence/finale_live_session_evidence.txt`, made by `scripts/finale_wk_session_evidence.py` from the seat's tapes. Every line in it is [LIVE] (venue frames or the bot's log) or marked [DERIVED].

* Seat net worth on the exchange leaderboard, all 3 venues, including the granted inventory: $620,217 (11:23:44) → $627,973 (14:00:16), **+$7,757**.
  Max drawdown **$2,330 (0.37 %)** at 12:01:36. Fees paid $231.71.
* The bot's session P&L (its own fills only), sampled with all venues up: final −$2,869 at the close; max drawdown from its peak $2,939.
* 1,264 fills; 2,023 orders (primary 653, feed-8767 631, feed-8773 739).
* Limits:
  * refusals by reason: max net 38,571 (mostly the 0.5 s close-out retry loop), reduce-only 13,358, refusals while killed 13,063, no fresh venue reference 2,064, LULD collar 1,746;
  * 27 position-stop triggers.
  * Margin ratio at the close 6.2 – 7.5; never liquidated.
* Shocks: 23 FLASH, 12 economic prints, 14 trading halts, 5 SSR events (all venues).
  * 76 one-update price gaps put a symbol in reduce-only for 60 s.
  * There were 17 re-entry waits after a resume and 0 attempts into a halt.
* IPO: none in this session (the IPO bid is off in the finale preset). ARENA-10: 0 orders, max position 0.
* **P&L variability, all seat level:**
  * 1-minute changes of seat net worth: sd $307, worst −$1,530, best +$1,840 (n = 157);
  * 1-minute changes of the bot's own-fill P&L: sd $131, worst −$694, best +$397;
  * own-fill P&L per half hour: 11:00 −$17 · 11:30 −$928 · 12:00 +$277 · 12:30 −$316 · 13:00 −$468 · 13:30 −$1,266 · 14:00 −$152.
* **Transaction costs** (our 1,264 fills): turnover $347,086; taker fees $231.47; maker rebates $0; **net 6.7 bp of turnover**.
  * By venue: feed-8767 $164k / $114.98 · feed-8773 $183k / $109.60 · primary $172 / $6.89 (the 400 bp primary fee made us use touch orders there).
* **Failure attribution:**
  * own-fill P&L by symbol before fees: GOOGL −$877, MSFT −$773, AMD −$499, TSLA −$406, AAPL −$238, AMZN −$180, NVDA −$66, META +$388. These are all sells into the secondaries' afternoon rally.
  * Of the 98 directional headlines: 42 got an order (41 ACKed). Of the others, the net cap refused 21, 14 formed no order (no two-sided quote, throttle or duplicate), the LULD collar refused 11 (the pre-12:26 defect), reduce-only refused 7, and the kill refused 3.
* **Seat vs team:** every number in this file is seat 6_rings_trader_1 only. Team-level results (all desks, season blocks, the official leaderboard) are in `POSTMORTEM.md` §2 and `docs/ops/`, and are not attributed to this seat.

* Session P&L (our own fills since 11:23:43, how the risk layer measures it): **−$2,833.36** at 14:00:41.
* Exchange-reported net worth just before the close: primary $335,915.38 · feed-8773 $156,798.21 · feed-8767 $135,260.65
  (these include the granted inventory and are not strategy P&L).
* Why the strategy lost: the net/gross caps blocked almost every buy, so desk and news orders were sells; on the
  secondaries they built **strategy shorts of about −$78k against +$105k of account longs** (13:50). The secondaries
  rallied and the session-P&L stops, which measure only our own fills, moved toward −$2,500 while the account as a
  whole was hedged. The tells' economics were known in advance to be negative after the spread (+13.3 bp mean move vs
  8.0 bp half-spread, research/phase5/results/desk_tells.json): the desk orders were for the Part A score, not profit.

## Replay of the live tape through `scripts/replay_session.py` [REPLAY]

The primary-venue tape of the third process (code `76628a6`) was turned into a recording by
`scripts/finale_wk_tape_to_replay.py`. The window runs from its connect frames at 12:47:15 to 12:58:00, 11,064 frames, served at ×1, and the
same bot was run against it (primary only, no fills, fresh risk state).

`scripts/finale_wk_replay_compare.py` gives the result:
* both primary headlines in the window got the same decision (NVDA buy, META sell);
* **all 76 live desk decisions reappear in the replay** (same symbol and side within 1.5 s); 76 of the replay's 80 match live.

The replay sent every order, while live sent 55 of the 76. That is expected: the live risk layer knew all three venues'
positions (max net) and its own fills, and the replay does not. Commands and output are in
`docs/wk/evidence/replay_live_tape_primary_1247_1258.txt`. This is not a replay of the course's own market recording, which is
not available to us.

## Evidence (paths)

* In git: `docs/wk/evidence/finale_live_summary_1400.txt` (the 14:00 report), `docs/wk/evidence/deploy_gate_*.txt`
  (the two restart gates), `scripts/finale_wk_news_score.py` and `scripts/finale_wk_desk_score.py` (the scoring code,
  rerunnable on the tapes: `FINALE_SESSIONS=<dir> python scripts/finale_wk_news_score.py`).
* Local only (GB): `phase5_finale_evidence_20261206/` (kept next to the repo on the operator's machine) — every tape, decision log and
  console log of the five starts on the seat, rehearsal outputs, the hotfix patches, `MANIFEST.sha256` (60 files).
* Not available locally: the course's own Dec 6 recording (`session_week10_20261206_171016_market.jsonl.gz`, used by
  Yiran for the trader_3 replay in `docs/ops/s9_replay_summary.txt`). With it, `scripts/replay_session.py` can replay the
  session for `team.trader_finale_wk` the same way.
