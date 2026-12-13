"""Seat 6_rings_trader_2 (Jiacheng): the bot this seat runs.

One file per seat (team/trader_1.py ... team/trader_4.py). This one runs the finale
bot in team/seat2/ (the bot that traded the 2026-12-06 make-up finale block):
  * the house desk's tells: 3 or 6 shares → follow, 4 or 5 → fade
    (team/seat2/finale.py; rule learnt by research/seat2/tells_model.py)
  * NEWS headlines scored by TF-IDF + logistic regression (team/seat2/finale_news.py,
    trained by research/seat2/news_model.py on the practice headline set)
  * ARENA-10 futures kept deliberately flat
  * all on top of RiskTrader's hard limits, halts, flashes and reconnects (team/seat2/trader.py)

Run:   TICK_INTERVAL=0.25 make trader TRADER_MODULE=team.trader_2 BOT=6_rings_trader_2
Older weeks' strategies: STRATEGY=momentum|event|link python -m team.seat2.trader
"""

from __future__ import annotations

from team.seat2.finale import FinaleTrader

Trader = FinaleTrader           # the class this seat runs


def main() -> None:
    try:
        Trader().run()
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")


if __name__ == "__main__":
    main()
