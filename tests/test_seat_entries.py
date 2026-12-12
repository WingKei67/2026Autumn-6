"""One file per seat: team/trader_N.py runs that seat's bot.

Run:  PYTHONPATH=engine:. pytest tests/test_seat_entries.py -v
"""
from __future__ import annotations

import pytest
from trader import config

import team.trader_3 as seat3
from team.trader_shipped import ShippedTrader


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RISK_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TEAM_ID", "t3")


def test_seat_3_runs_the_shipped_finale_bot():
    assert seat3.Trader is ShippedTrader


def test_seat_3_main_starts_it_live_with_the_trip_persisted(monkeypatch):
    started = []
    monkeypatch.setattr(seat3, "_run", started.append)
    seat3.main()
    (bot,) = started
    assert isinstance(bot, ShippedTrader) and bot.persist_trip is True


def test_seat_3_main_exits_quietly_on_ctrl_c(monkeypatch, capsys):
    def interrupted(_bot):
        raise KeyboardInterrupt
    monkeypatch.setattr(seat3, "_run", interrupted)
    seat3.main()
    assert "Trader stopped" in capsys.readouterr().out
