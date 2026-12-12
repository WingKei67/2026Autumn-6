# trader_1 finale models: desk-tell rule and news sentiment. Definitions, splits, denominators

Owner: Yao Zhao. The code is in `research/phase5/desk_tells.py`, `research/phase5/news_sentiment.py` and `research/phase5/replay_finale.py`.
The numbers are in `research/phase5/results/*.json`, except the live rows, which come from `docs/wk/evidence/`.
`make finale-wk-research` re-fits both models and `make finale-wk-replay` re-scores them, given the course data
(`week09_history/`, `finale_headlines_practice.csv`).

**Accuracy conditional on trading and coverage are reported separately everywhere.**

## 1. Desk tells (ML: a rule fitted on data)

**Data.** The course's `week09_history`: 200 sessions × 2,400 ticks, 1,401,330 desk prints, 145,988 tells and 88,197 large orders.

**Definitions** (all taken from what the desk printed):
- **Desk print:** a trade whose `buyer_id` or `seller_id` is `house_desk`.
- **Group:** the desk's prints in one (session, symbol, tick, side). Live, a group is the desk's prints within 0.15 s.
- **Tell:** a group of total size q ≤ 8.
- **Large order:** a run of at least 3 consecutive ticks of one size (> 8) and one side.

**Features used by the model:** the tell's group total q and its side s (±1). Nothing else enters the rule.
- **Label:** the side of the large order on the same symbol that starts exactly 3 ticks after the tell; 0 if none starts then.
- **Model:** W = s · m(q), with m(3) = m(6) = +1, m(4) = m(5) = −1 and m(1, 2, 7, 8) = 0 (abstain).
- **How m was set:** from the train split only (`fit_size_rule`, margin 0.15). For each size, p_same = P(label = s) among announcing train tells; m = +1 if p_same ≥ 0.65, −1 if ≤ 0.35, else 0. Train p_same = .855, .150, .156, .841 for sizes 3, 4, 5, 6; sizes 1, 2, 7, 8 sit at .49–.50.

**Split:** by session, train 0–139 and test 140–199 (60 sessions), plus 5-fold cross-validation by session. No session is in both sides of any split.

**Metric:**
- A **scored moment** is a tell where the rule trades (m ≠ 0) *and* the label ≠ 0.
- **Hit rate** = correct / scored moments.
- **Coverage** = scored moments / all announcing tells (label ≠ 0) in the test sessions.

| test sessions 140–199 | traded tells | scored moments | correct | hit rate (95 % CI) | coverage of announcing tells |
|---|---:|---:|---:|---|---:|
| **rule (ours)** | 21,494 | **8,191** | **6,923** | **84.5 %** (83.7–85.3) | 8,191 / 24,890 = 32.9 % |
| w9_starter baseline: follow the tell's side | every tell | 24,890 | 12,350 | 49.6 % (49.0–50.2) | 100 % |
| w9_starter baseline: 10-tick momentum | every tell | 24,767 | 11,671 | 47.1 % | 100 % |
| fade the tell (the starter's "careful" note) | every tell | 24,890 | 12,540 | 50.4 % | 100 % |

- **Trades with no score:** the rule also traded 13,303 tells that announced nothing (label 0); they are not scored.
- **Abstentions counted as wrong:** across all announcing tells the rule is right on 6,923 / 24,890 = 27.8 %.
- **Per test session:** median 84.4 %, minimum 77.5 %.
- **5-fold CV by session:** 84.7 % ± 0.5 %.

**Look-ahead and leakage checks:**
1. Split by session, and the multipliers come from train only. The test split was scored once.
2. Every feature is known at decision time. The group is closed before we act (live: 0.15 s after its last print, then a 1.5 s deadline), while the label lies 3 ticks in the future and is used only for scoring.
3. A shuffled-label control scores 50.4 %, so the pipeline leaks nothing.
4. A gradient-boosted model on more features does worse, 63.2 % (`gbm_vs_rule`); the 8-number rule is not an overfit.

**Economics** (same file): the next move averages +13.3 bp against an 8.0 bp median half-spread. That is **−2.6 bp per round trip at zero fee**: a scoring signal, not a profit signal.

**Live, Dec 6** (an estimate of the unpublished scorer, from the seat's tapes):
- **The hosted desk was different:** it worked large orders as 9–10-share prints about 0.6 s apart, not 12–20-share runs. A live **moment** is one desk working order (desk prints ≥ 9 shares, grouped within 0.15 s) whose first print lands 0.3–5 s after one of our desk orders on that venue and symbol. It is counted once.
- **Right:** our side equals the desk's side.
- **Result:** across all venues, **342 moments of 1,760 desk orders, 258 right = 75.4 %**; primary 119 of 636, 90 right = 75.6 %.
- **Against held out:** 84.5 % held out → about 75 % live.

## 2. News sentiment

**Data.** `finale_headlines_practice.csv`: 1,000 headlines, 905 unique, 380 unique once the company is masked. Tones: 420 negative / 368 positive / 212 neutral.

**Split:**
- Grouped by masked text, so a template never sits on both sides: GroupShuffleSplit 70/30, seed 0.
- Train 680, test 320: **255 directional, 65 neutral**. Plus 5-fold GroupKFold.
- The trade threshold (0.95) was chosen by cross-validation on train only.

**Model:**
- The company name is masked.
- A template table maps masked text to tone, built from train.
- A multinomial logistic regression runs on word uni- and bigrams.
- The **ensemble** trades only when a template or the logistic gives P(direction) ≥ the threshold *and* they don't disagree; otherwise it abstains.

**Metrics:**
- **Coverage** = traded directional / directional headlines.
- **Accuracy on traded** = correct / traded directional.
- **All-directional accuracy** = correct / directional (an abstention counts as wrong).
- **Neutral traded rate** = traded neutral / neutral headlines.

| grouped test (unseen templates) | traded / 255 directional | coverage | correct | accuracy on traded | all-directional | neutral traded |
|---|---:|---:|---:|---:|---:|---:|
| **ensemble (shipped decision rule)** | 139 | 54.5 % | 125 | **89.9 %** | 49.0 % | **0 / 65** |
| logistic alone | 65 | 25.5 % | 56 | 86.2 % | 22.0 % | 0 / 65 |
| lexicon baseline | 152 | 59.6 % | 138 | 90.8 % | 54.1 % | 6 / 65 (9.2 %) |
| course's 3-word example | 22 | 8.6 % | 22 | 100 % | 8.6 % | 0 / 65 |

- **5-fold grouped CV of the ensemble** (mean of folds): accuracy on traded **82.4 %** (worst fold 69.1 %), coverage 58.5 %, neutral traded 0 % in every fold.
- **Three-class accuracy** of the logistic: 64.7 %.
- **Why the grouped split matters:** a *random* split, where templates are seen, gives 99.9 %. That is the leak the grouped split avoids, so the 82–90 % figures are the honest ones.

**The shipped model is fitted on all 1,000 rows.** So `replay_finale.json`'s 226/226 on the 320 test headlines is in-sample for the model. That replay checks the live path (parsing, symbol mapping, order side, latency), not accuracy:
- decision + send p50 167 µs, p99 267 µs offline;
- 226 of 255 directional traded, 0 of 65 neutral.

**Live, Dec 6** (all three venues; each unique headline once; from the seat's tapes):
- **Headlines:** our model called **98 directional** and **36 neutral**.
- **Reactions:** the bot's order was ACKed on **41 directional**: coverage 41.8 %, primary 16 / 32.
- **Correctness:** "right" means the net side of *all* our orders on that venue and symbol in the 60 s after the headline matches the 60 s mid move (≥ 5 bp). That gives **34 right, 6 wrong, 1 flat → 34 / 41 = 82.9 %** (primary 14 / 16).
- **Neutral:** news orders on neutral headlines 0 / 36. Any order of ours in a neutral headline's window, all of them close-outs: 3 / 36.
- **Latency:** NEWS frame on our tape → our order frame: **n = 43 news orders, p50 31 ms, p90 46 ms, max 52 ms**.
- **Why 57 directional calls got no reaction:**
  - positive headlines were refused by our own $100k net cap;
  - the collar defect before 12:26 blocked orders on the secondaries;
  - the 12:12–12:26 kill;
  - SSR.
- **Against held out:** 82–90 % held out → 83 % live (accuracy on traded). Live coverage is 41.8 % against 54.5 % held out.
