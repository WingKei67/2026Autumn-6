# POSTMORTEM — Team 6 Rings

**Team:** Yao Zhao, Jiacheng Li, Yiran Shao, Zhuoyan Ma · **Demo:** TODO link · **Repo (season tag):** TODO link

<!-- 2-3 pages. Each owner fills only their own TODO. (recon.) = rebuilt from our tapes, not the official score. -->

## 1. Strategy

We split $1M into a broker desk (40 %) and four trader desks (15 % each), and bought no exchange license. Each trader desk ran its own strategy. The broker desk was tried once and not continued.

| Desk | Owner | Edge harvested |
|---|---|---|
| broker | Jiacheng Li (trial only) | Market making, tried once: about 45 minutes in B7 (Nov 13), then not continued. No bot ran on this seat in the other blocks, so treat the seat as inactive. |
| trader_1 | Yao Zhao | Event plans; in the finale, tells and news (scored, not profitable). |
| trader_2 | Jiacheng Li | Momentum, then event and lead-lag trades over several venues. In the finale: the desk's tells (size 3/6 follow, 4/5 fade) and news scored by TF-IDF + logistic regression. Scored, not profitable at 400 bp. |
| trader_3 | Yiran Shao | Information the venue publishes before the price moves: event parameters, flashes, lead-lag links, and in the finale the desk's tells and the news tape. It trades only when the edge beats fees. |
| trader_4 | Zhuoyan Ma | Event trades sized to the fee: a move is traded only if it clears 2.5 × the taker fee at 60 % capture (weeks 6-7); in week 8, lead-lag links routed to the cheapest of 5 venues. In the finale: the desk's tells (3/6 follow, 4/5 fade) and news scored by TF-IDF + logistic regression with a lexicon check. Scored, not profitable at 400 bp. |

**Allocation.**
- *Worked:* four independent strategies diversified the team. Skipping the license cost nothing, because we routed to other teams' venues at 7-15 bp.
- *Didn't:* the most capital (40 %) sat on the broker seat, which we tried once and then left idle. Its starting inventory still swung with the market (DD 6.5 % in B6, recon.). And nobody owned team-level risk.

## 2. Result, risk-adjusted

**Official: 3rd of 18, season score −0.151.** The score is the mean of 8 blocks; ours had a standard deviation of 0.219, against 0.133 for the winner. Net worth rose $604k, but the season return was −0.04 %.

| | B1 | B2 | B3 | B4 | B5 | B6 | B7 | B8 |
|---|---|---|---|---|---|---|---|---|
| Us | −0.009 | −0.013 | −0.180 | −0.141 | −0.316 | **−0.631** | −0.042 | **+0.121** |
| Median | −0.012 | −0.095 | −0.205 | −0.169 | −0.355 | −0.648 | −0.034 | +0.098 |

B6 (fast market) alone cost −0.079 of the season mean. The winner held it to −0.262.

**By desk (recon.; blocks B1 and B4-B8):**

| Desk | P&L per block | Worst DD | Risk carried |
|---|---|---|---|
| broker | −$18.8k to +$18.0k | 6.5 % | no bot except the B7 trial (472 fills, realized −$7.9k); the rest is the starting inventory moving with the market |
| trader_1 | +$3.6k to +$15.7k | 1.8 % | finale: own shorts −$78k |
| trader_2 | +$1.1k to +$15.4k | 2.4 % | finale: gross $185k-200k, long only, leverage ≤ 0.59 |
| trader_3 | +$1.0k to +$17.4k (sd $5.2k) | 1.1 % | max gross $103k, leverage 0.28 |
| trader_4 | +$1.1k to +$13.6k | 3.0 % | finale: strategy book ≤ 48 sh over ≤ 9 names, worst −$1.0k; 4 % per-name stop |

Most of this P&L is the granted inventory moving with the market. In the finale, trader_3 realized −$17: the max-net limit blocked 3,613 strategy orders.

## 3. What the leaderboard taught us

- **We chased dollars, not the score.** A return below the risk-free drift scores below zero.
- **Shocks decided the season.** The winner lost least in B5 and B6.
- **Fees.** The primary's 400 bp taker fee made most trading there uneconomic.
- **IPOs.** ORCA and LUNA both priced at the top of their range. Our low bids got nothing.
- **Venue-local checks.** trader_1's collar used the primary's price: auto-kill 12:12.
- **Scoring trades cost money.** In the finale, trader_2 paid $2.9k in fees on 228 one-share orders. That is more than its −$2.1k net-worth change. It also scored one negative headline as neutral (MSFT "fails to win approval", −0.04).
- **Fill rate is part of the edge.** In week 6, trader_4 was right on INTC (−6 %) but filled 10 of 450 shares, and on MSFT the fees ($408) beat the gross ($276). Since then the fee hurdle assumes we capture only 60 % of a move.
- TODO (other desks): one line each.

## 4. Finale (Sun Dec 6) — replay evidence

The finale was re-run on Sunday. Live numbers: `docs/ops/s9_partA.txt`. We also replayed the recording through the bot with `scripts/replay_session.py` (`docs/ops/s9_replay_summary.txt`, six snapshots `docs/ops/s9_replay_*.svg`): a news trade, a flash fade, an event de-risk, and two risk blocks (reduce-only, fat finger).

<img src="docs/ops/s9_replay_1_news.svg" width="49%"> <img src="docs/ops/s9_replay_4_fat_finger.svg" width="49%">

| Check | trader_3 | trader_1 | trader_2 | trader_4 | Bar |
|---|---|---|---|---|---|
| Connected | 92.9 %, no liquidation | 90.0 % | 1 connection all block; 84.4 % by 5 s gaps (the venue was slow) | 1 connection all block; 84.6 % by 5 s gaps (100 % at 15 s) | ≥ 80 % |
| Futures | 0 ARENA-10 orders (flat) | 0 orders | 0 orders | 0 orders | no margin call |
| Tells | 592 moments, 68.6 % right | 342, 75 % | 89 moments, 69.7 % right (z 3.7) | 58 moments, 63.8 % right (z 2.1) | ≥ 50 at ≥ 65 % |
| News | 99/99 directional right; 2/37 neutral traded | 34/41; 0/36 | 36/36; 0/9 | 36/36; 1/9 | ≥ 65 %; < 40 % |

- Risk guards fired 9,952 times, mostly the LULD collar and max net.
- We restarted 8 times; the 13:27 restart switched the tells off after they decayed.
- At 400 bp, tell and news orders were shown but not fillable: they earned direction credit, not money.

## 5. Machine learning — the desk's tells

- **Features:** the tell size q and p, the side of the previous tell.
- **Label:** the desk's work side 3 ticks later.
- **Model:** the rule W = p·g(q), with nothing fitted. Split by session: train on 0-139, test on 140-199.
- **Out of sample:** **84.4 %**, against the w9_starter baselines of 49.6 % (follow the side) and 50.0 % (momentum).
- **Live:** the rule fell to 65.9 %; our orders scored 68.6 %.

## 6. News tape — sentiment model

- **Model:** reduce each headline to a template skeleton and look its tone up in a table built from the 1,000 practice headlines. Unseen skeletons fall back to a lexicon. An n-gram model scored below 50 %, so we dropped it.
- **Practice set:** on a held-out time split, 155/155 directional right and 0/45 neutral traded.
- **Live:** on all three venues, the price 60 s later followed the tone for 89 of 106 directional headlines (84 %); at 30 s it was 73 % (`docs/ops/s9_news_follow.txt`).

## 7. Another month (ranked)

1. **Hedge the inventory and share one team risk budget.** B5 and B6 cost about −0.12 of the season mean.
2. **Run the broker, or don't fund it.** 40 % of our capital sat on a seat we tried once and dropped. Either make it a real market maker with inventory limits for shocks, or move that capital to the desks that trade.
3. **Auto-disable a model whose live hit rate decays.** The tells fell from 84 % to 66 %.
4. **Size limits relative to the inventory.** The strategy could not trade.
5. **Hot-reload the configuration.** We restarted 8 times.

## Who did what

Jiacheng Li: trader_2 and its bots, and a one-off broker trial in B7. Phase 1: own books, reconnect, typed wire, the ORCA IPO. Phase 2: momentum signal and backtests. Then event and lead-lag trading, and the finale bot (`team/seat2/`). Also its tell rule and news model (`research/seat2/`) and its finale log evidence (`docs/ops/s9_partA_trader2.txt`).

Yao Zhao: trader_1, its finale bot, models, hotfixes (`docs/wk/CONTRIBUTION_wk.md`).

Yiran Shao: trader_3, its bots, the tell and news models, and the evidence scripts.

Zhuoyan Ma: trader_4 and its bots: the fee-gated event rider, the week-8 lead-lag router, and the finale tells/news bot with its TF-IDF + logistic regression news model (`team/seat4/`); the Phase 3 risk submission; the seat-4 entry point (`team/trader_4.py`) and tests (`tests/seat4/`); its finale evidence (`docs/ops/s9_tells_trader4.txt`).