"""Fixtures for the Trader 1 tests (team/trader_wk.py, ported from ee28a88, Yao Zhao).

The original conftest isolated the seat's persisted risk state per test; without it a test writes
team/state/<seat>_risk.json and the next test restores from it. Same isolation, scoped to tests/wk/.
"""
import pytest


@pytest.fixture(autouse=True)
def _isolate_trader_wk_seat_state(monkeypatch, tmp_path):
    import team.trader_wk as trader_module
    monkeypatch.setattr(trader_module, "STATE_DIR", tmp_path / "seat_state")
