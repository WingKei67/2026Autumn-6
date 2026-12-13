"""Seat 2's entry point: team/trader_2.py runs the finale bot in team/seat2/."""
from __future__ import annotations

import team.trader_2 as seat2
from team.seat2.finale import FinaleTrader


def test_seat_2_runs_the_finale_bot():
    assert seat2.Trader is FinaleTrader


def test_seat_2_main_starts_it(monkeypatch):
    started = []
    monkeypatch.setattr(FinaleTrader, "run", lambda self: started.append(self))
    seat2.main()
    (bot,) = started
    assert isinstance(bot, FinaleTrader)


def test_seat_2_main_exits_quietly_on_ctrl_c(monkeypatch, capsys):
    def interrupted(self):
        raise KeyboardInterrupt
    monkeypatch.setattr(FinaleTrader, "run", interrupted)
    seat2.main()
    assert "Trader stopped" in capsys.readouterr().out
