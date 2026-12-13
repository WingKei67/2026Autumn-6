"""team/trader_4.py runs seat 4's finale bot (team/seat4/)."""
from __future__ import annotations

import team.trader_4 as seat4
from team.seat4.trader import MyTrader


def test_seat_4_runs_the_seat4_finale_bot():
    assert seat4.Trader is MyTrader


def test_seat_4_main_starts_the_bot(monkeypatch):
    started = []
    monkeypatch.setattr(MyTrader, "run", lambda self: started.append(self))
    seat4.main()
    assert len(started) == 1 and isinstance(started[0], MyTrader)


def test_seat_4_main_exits_quietly_on_ctrl_c(monkeypatch, capsys):
    def interrupted(self):
        raise KeyboardInterrupt
    monkeypatch.setattr(MyTrader, "run", interrupted)
    seat4.main()
    assert "Trader stopped" in capsys.readouterr().out
