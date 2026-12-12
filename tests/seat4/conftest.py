"""Seat 4's bot tests (team/seat4/). Its risk layer persists the kill switch under
team/state/: tests use a temp dir, so a real latch on a developer's machine never leaks in."""

import pytest


@pytest.fixture(autouse=True)
def _isolate_seat4_risk_state(monkeypatch, tmp_path_factory):
    import team.seat4.risk as risk
    monkeypatch.setattr(risk, "STATE_DIR", tmp_path_factory.mktemp("seat4_risk_state"))
    yield


@pytest.fixture(autouse=True)
def _no_scenario_env(monkeypatch):
    """Tests must not inherit a week from the developer's shell."""
    monkeypatch.delenv("GAME_WEEK", raising=False)
    monkeypatch.delenv("SCENARIO_PATH", raising=False)
    yield
