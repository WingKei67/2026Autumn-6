"""Seat 1's entry point, team/trader_1.py (one file per seat, like tests/test_seat_entries.py for seat 3).

Run:  PYTHONPATH=engine:. pytest tests/wk/test_wk_seat_entry.py -v
"""
from __future__ import annotations

import pytest
from trader import config

import team.trader_1 as seat1
from team.trader_finale_wk import FinaleTrader


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                  # any session file the bot opens lands in tmp, not the repo
    monkeypatch.setattr(config, "TEAM_ID", "t1")


def test_seat_1_runs_the_trader1_finale_bot():
    assert seat1.Trader is FinaleTrader
    assert FinaleTrader.__module__ == "team.trader_finale_wk"


def test_seat_1_main_starts_a_finale_trader(monkeypatch):
    started = []
    monkeypatch.setattr(seat1, "_run", started.append)
    seat1.main()
    (bot,) = started
    assert isinstance(bot, FinaleTrader)


def test_seat_1_main_exits_quietly_on_ctrl_c(monkeypatch, capsys):
    def interrupted(_bot):
        raise KeyboardInterrupt
    monkeypatch.setattr(seat1, "_run", interrupted)
    seat1.main()
    assert "Trader stopped" in capsys.readouterr().out
