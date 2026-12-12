"""Seat 6_rings_trader_1 (Yao Zhao): the bot this seat runs.

One file per seat (team/trader_1.py ... team/trader_4.py). This one points at the trader_1 finale bot,
team/trader_finale_wk.py: the code that ran on this seat in the Dec 6 finale from 12:47:14 to the close
(commit 76628a6; renamed, logic unchanged). The seat's season strategy, Trader 1, is team/trader_wk.py
(make trader TRADER_MODULE=team.trader_wk BOT=6_rings_trader_1). Nothing else moves.

Run:  make trader TRADER_MODULE=team.trader_1 BOT=6_rings_trader_1
"""

from __future__ import annotations

from team.trader_finale_wk import FinaleTrader, _run

Trader = FinaleTrader          # the class this seat runs


def main() -> None:
    try:
        _run(FinaleTrader())
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")


if __name__ == "__main__":
    main()
