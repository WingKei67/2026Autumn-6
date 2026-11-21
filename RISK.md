# RISK.md — Team 6 Rings, Phase 3

**Team:** Yao Zhao, Zhuoyan Ma, Jiacheng Li, Yiran Shao · **Seat:** `6_rings_trader_4` · **Code:** `team/risk.py`, wired into `team/trader.py` (⑪) · **Evidence:** `RISK_EVIDENCE.md`

**Where the checks run.** `signals()` checks every order before it is emitted, and `_Bot._place_order` checks again before the wire, counting in-flight orders as held. A breaching order is clipped to what fits or never sent. Exposure-reducing orders always pass. Stops run once a second.

**What the stops touch.** Stops and flatten act on the **strategy book** (our own fills) and never on the weekly share grant. Limits count the whole position, as the venue does.

| Guard | Threshold (NW = start net worth) | Why |
|---|---|---|
| Position | min(seat cap 300, limit 1,000); in-flight orders count | Team-wide limit; two unfilled orders must not add past it |
| Gross / net notional | ≤ 1.4 × NW / ≤ 1.1 × NW | Full strategy size ≈ 1.0 × NW (grant 0.4 + market ride 0.6). At 1.4× gross, equity/gross ≈ 0.7 ≫ the venue's 0.25 margin call |
| One order · price collar | ≤ $60k · within 7% of the mark | Largest real order: 150 sh × ~$400. LULD band is 8%, so we never take a PRICE_BAND reject |
| Position stop | 4% adverse move, or −$2,000 → flatten, symbol closed 300 s | Backstop to the ride's own 0.5 × \|move\| stop (1.5–4.5%). $2k ≈ 3% of a 0.30 × NW ride. 300 s = halt length |
| Session stop | −1% NW → exits only · −2% NW → kill + flatten | Worst live session −$203 (≈ −0.1%); worst backtest tape −$141. Only a broken strategy reaches −1% |
| Kill: rejects / errors | 3 rejects in 30 s · 3 exceptions in 60 s → halt | Rule is < 10 rejects; Nov 6 had 2 in the whole block, so 3 in 30 s is a loop |
| Kill: disconnect | outage > 60 s, or 3 drops in 10 min → halt | Live reconnects take 1–2 s. Nov 13 the laptop slept 17 min: stale state |
| Halt re-entry | nothing for 5 s after a resume; then entries need a spread ≤ 1.5% | 5 s ≈ 3 venue ticks. On Nov 6 the old bot re-entered within the same second as all 7 resumes |

**Kill switch.**
- **Auto triggers:** the rows above.
- **By hand, mid-session:** `python -m team.risk 6_rings_trader_4 halt|flatten|off`. This writes `team/state/<seat>.kill`, which the bot reads every second.
- **Halt** refuses every order that adds risk; exits pass. **Flatten** also sends IOC exits back to a flat strategy book, at most 3% through the mark.
- **Latch:** it stays tripped across restarts until `off`.

**On a halt or shock.**
1. TRADING_HALT, MARKET_HALT, or a SYMBOL_HALTED reject (the venue never re-sends halts after a reconnect) marks the symbol halted. Nothing is sent on it, exits included, so there are no rejects; other symbols trade on.
2. On resume, hold 5 s, then re-enter only into a sane spread. A halt missed while we were disconnected expires at the venue's resume time.
3. A SHOCK on many symbols is sized as one market-wide event: the 0.6 × NW budget is split across them.

**Judgement.** On the week 2, 3, 4 and 6 recordings at four latencies, P&L is identical with and without the risk layer. It intervened only for one 4.2% position stop and 8 post-resume holds, and blocked no entries.
