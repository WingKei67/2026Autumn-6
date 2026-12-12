"""Seat 6_rings_trader_4 (Joanna): the bot this seat runs.

One file per seat (team/trader_1.py ... team/trader_4.py). This one runs the finale
bot in team/seat4/ (the bot that traded the 2026-12-06 make-up finale block):
  * NEWS headlines → 1 share in the headline's direction (team/seat4/news_model.py)
  * the house desk's tells: 3 or 6 shares → follow, 4 or 5 → fade (team/seat4/desk_tells.py)
  * ARENA10 futures kept deliberately flat; risk layer and kill switch in team/seat4/risk.py

Run:   scripts/run_seat4.sh                    (finale settings, keeps the Mac awake)
  or:  make trader TRADER_MODULE=team.trader_4 BOT=6_rings_trader_4
Halt:  python -m team.seat4.risk 6_rings_trader_4 halt|flatten|off
"""

from __future__ import annotations

from team.seat4.trader import MyTrader

Trader = MyTrader               # the class this seat runs


def main() -> None:
    try:
        Trader().run()
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")


if __name__ == "__main__":
    main()
