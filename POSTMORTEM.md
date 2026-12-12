# POSTMORTEM — Team 6 Rings

**Team:** Yao Zhao, Jiacheng Li, Yiran Shao, Zhuoyan Ma · **Demo:** TODO link · **Repo (season tag):** TODO link

<!-- 2-3 pages. Each owner fills only their own TODO. (recon.) = rebuilt from our tapes, not the official score. -->

## 1. Strategy

We split $1M into a broker desk (40 %) and four trader desks (15 % each), and bought no exchange license. Each desk ran its own strategy.

| Desk | Owner | Edge harvested |
|---|---|---|
| broker | TODO | TODO |
| trader_1 | Yao Zhao | Calendar and shock events: ride good news, fade bad, with inventory-aware stops. In the finale, the desk's tells (a size rule) and the news tape on all three venues, as a scoring signal: after the spread a tell loses about 2.6 bp per round trip. |
| trader_2 | TODO | TODO |
| trader_3 | Yiran Shao | Information the venue publishes before the price moves: event parameters, flashes, lead-lag links, and in the finale the desk's tells and the news tape. It trades only when the edge beats fees. |
| trader_4 | TODO | TODO |

**Allocation.**
- *Worked:* four independent strategies diversified the team. Skipping the license cost nothing, because we routed to other teams' venues at 7-15 bp.
- *Didn't:* the most capital sat on the riskiest desk (broker DD 6.5 % in B6, recon.), and nobody owned team-level risk.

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
| broker | −$18.8k to +$18.0k | 6.5 % | TODO |
| trader_1 | +$3.6k to +$15.7k | 1.8 % | finale: −$78k strategy shorts vs +$105k account longs (13:50); session P&L −$2.8k |
| trader_2 | +$1.1k to +$15.4k | 2.4 % | TODO |
| trader_3 | +$1.0k to +$17.4k (sd $5.2k) | 1.1 % | max gross $103k, leverage 0.28 |
| trader_4 | +$1.1k to +$13.6k | 3.0 % | TODO |

Most of this P&L is the granted inventory moving with the market. In the finale, trader_3 realized −$17: the max-net limit blocked 3,613 strategy orders.

## 3. What the leaderboard taught us

- **We chased dollars, not the score.** A return below the risk-free drift scores below zero.
- **Shocks decided the season.** The winner lost least in B5 and B6.
- **Fees.** The primary's 400 bp taker fee made most trading there uneconomic.
- **IPOs.** ORCA and LUNA both priced at the top of their range. Our low bids got nothing.
- **Every venue check needs that venue's data.** trader_1 was auto-killed at 12:12: its LULD collar judged a feed-8773 price against the primary's reference. Two tested hotfixes went live at 12:26 and 12:47 (`docs/wk/FINALE_LIVE_trader1_20261206.md`).
- TODO (other desks): one line each.

## 4. Finale (Sun Dec 6) — replay evidence

The finale was re-run on Sunday. Live numbers: `docs/ops/s9_partA.txt`. We also replayed the recording through the bot with `scripts/replay_session.py` (`docs/ops/s9_replay_summary.txt`, six snapshots `docs/ops/s9_replay_*.svg`): a news trade, a flash fade, an event de-risk, and two risk blocks (reduce-only, fat finger).

<img src="docs/ops/s9_replay_1_news.svg" width="49%"> <img src="docs/ops/s9_replay_4_fat_finger.svg" width="49%">

| Check | trader_3 | trader_1 (recon.) | Bar |
|---|---|---|---|
| Connected | 92.9 %, no liquidation | 90.0 %, no liquidation | ≥ 80 % |
| Futures | 0 ARENA-10 orders (flat) | 0 ARENA-10 orders (flat) | no margin call |
| Tells | 592 moments, 68.6 % right | 342 moments, 75 % right (primary 119, 76 %) | ≥ 50 at ≥ 65 % |
| News | 99/99 directional right; 2/37 neutral traded | 34/41 ACKed reactions right (primary 14/16); 0/36 neutral traded | ≥ 65 %; < 40 % |

- Risk guards fired 9,952 times, mostly the LULD collar and max net.
- We restarted 8 times; the 13:27 restart switched the tells off after they decayed.
- At 400 bp, tell and news orders were shown but not fillable: they earned direction credit, not money.
- trader_1 was auto-killed at 12:12:42 (13 PRICE_BAND rejects) and restarted twice with its risk state rebuilt from the tapes (P&L matched to the cent). Its soft stop fired at 13:50.

## 5. Machine learning — the desk's tells

- **Features:** the tell size q and p, the side of the previous tell.
- **Label:** the desk's work side 3 ticks later.
- **Model:** the rule W = p·g(q), with nothing fitted. Split by session: train on 0-139, test on 140-199.
- **Out of sample:** **84.4 %**, against the w9_starter baselines of 49.6 % (follow the side) and 50.0 % (momentum).
- **Live:** the rule fell to 65.9 %; our orders scored 68.6 %.
- **trader_1 (fitted separately):** a size-only rule (3 and 6 same side, 4 and 5 opposite): 84.5 % on 8,191 test moments; live 75 % (recon.).

## 6. News tape — sentiment model

- **Model:** reduce each headline to a template skeleton and look its tone up in a table built from the 1,000 practice headlines. Unseen skeletons fall back to a lexicon. An n-gram model scored below 50 %, so we dropped it.
- **Practice set:** on a held-out time split, 155/155 directional right and 0/45 neutral traded.
- **Live:** on all three venues, the price 60 s later followed the tone for 89 of 106 directional headlines (84 %); at 30 s it was 73 % (`docs/ops/s9_news_follow.txt`).
- **trader_1:** a template table plus a lexicon/logistic model; it abstains unless they agree. 82 % on unseen templates, 0 % neutral traded; live 34/41 (83 %).

## 7. Another month (ranked)

1. **Hedge the inventory and share one team risk budget.** B5 and B6 cost about −0.12 of the season mean.
2. **Broker inventory limits in shocks.** TODO (broker): the change.
3. **Auto-disable a model whose live hit rate decays.** The tells fell from 84 % to 66 %.
4. **Size limits relative to the inventory.** The strategy could not trade.
5. **Hot-reload the configuration.** We restarted 8 times.

## Who did what

Jiacheng Li：

Yao Zhao: trader_1. Trader 1 (`team/trader_wk.py`, on Jiacheng's Phase 1 base) and its research; the HW8 ML pipeline; the trader_1 finale bot (`team/finale_wk.py`, `team/trader_finale_wk.py`), its tell and news research, rehearsal, operator script and `make demo-wk`; the live Dec 6 operation and its two hotfixes. Details: `docs/wk/CONTRIBUTION_wk.md`.

Yiran Shao: trader_3, its bots, the tell and news models, and the evidence scripts.

Zhuoyan Ma：