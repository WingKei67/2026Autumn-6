# RISK.md — Team 6 Rings, Phase 3

**Team:** Yao Zhao, Zhuoyan Ma, Jiacheng Li, Yiran Shao · **Code:** `team/risk.py` (trader, wired into `team/trader.py` ⑪), `team/broker.py` (Jiacheng Li) · **Evidence:** `RISK_EVIDENCE.md` · **Roles in Session 6:** traders 1–4 and `6_rings_broker` (953 fills); no team venue.

**Trader.** Every order is checked when `signals()` emits it and again before the wire, with in-flight orders counted as held. No order, exits included, may take position, gross or net past its limit or worsen one already past it; it is clipped to the largest size that passes. Stops and flatten touch only the **strategy book** (our own fills), never the weekly grant.

| Guard | Threshold (NW = start net worth) | Why |
|---|---|---|
| Position | min(seat cap, 1,000) | Default 150; Session 6 and stress run used 300 |
| Gross / net | ≤ 1.4 × NW / ≤ 1.1 × NW | Strategy at full size ≈ 1.0 × NW |
| Order / collar | ≤ $60k / within 7% of mark | Largest order 150 × $400; LULD band 8% |
| Position stop | 4% adverse or −$2k → flatten, 300 s out | Backstop to the ride's own stop at half the move |
| Session stop | −1% exits only; −2% kill + flatten | Worst live session −0.1% |
| Kill: storms | 3 rejects / 30 s; 3 errors / 60 s | Rule < 10 rejects; Session 6 had 2 |
| Kill: disconnect | outage > 60 s or 3 drops / 10 min | Reconnects take 1–2 s |
| Resume | 5 s grace, then 60 s needing a valid book | Old bot re-entered within 1 s |

A **valid book** is finite, positive, two-sided and uncrossed, with spread ≤ 1.5% and a snapshot under 5 s old.

**Kill switch.** A human runs `python -m team.risk 6_rings_trader_4 halt|flatten|off`. Each command is read once, on the next loop pass; an `off` written before the current trip is ignored. Halt allows exits only. Flatten also exits until every strategy position is flat, and keeps halted symbols scheduled. The latch, pending exits and halts (market-wide included) survive restarts, and nothing is sent before the venue resync.

**On a halt.** Nothing is sent on the symbol, exits included; other symbols trade on. On resume we hold for the grace period, then require a valid book. A halt that ends while we are away expires at its end time.

**Broker.** The spread is max(base, 4 × mean move), capped at 2%. Quotes skew 20 bps against inventory at the 150 cap. Position plus resting quotes stays within the cap and the team limit, and below 70% equity only the reducing side is quoted. Halts cancel quotes until the resume, and the broker sends at most 10 messages/s.

**Session 6 replay** (§5, via `scripts/replay_session.py`; earlier live bot): no liquidation, max position 152 (cap 300), 0 orders into a halt, VLTA bid recorded, 99% connected, 2 rejects. **Impact:** on 4 sessions × 4 latencies, backtest P&L is identical with and without the risk layer (`evidence/risk_backtest_ab.txt`).
