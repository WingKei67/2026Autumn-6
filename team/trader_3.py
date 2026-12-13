"""Seat 6_rings_trader_3 (Yiran): the bot this seat runs.

One file per seat (team/trader_1.py ... team/trader_4.py); this one points at
the shipped finale bot, team/trader_shipped.py: the finale strategy
(team/trader_finale.py) behind the kill switch (team/kill_switch.py).
Nothing else moves; `TRADER_MODULE=team.trader_shipped` still works.

Run:  make trader TRADER_MODULE=team.trader_3 BOT=6_rings_trader_3
"""

from __future__ import annotations

from team.trader_finale import _run
from team.trader_shipped import ShippedTrader

Trader = ShippedTrader          # the class this seat runs


def main() -> None:
    try:
        _run(ShippedTrader(persist_trip=True))     # live: a guard trip writes the kill file
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")


if __name__ == "__main__":
    main()
