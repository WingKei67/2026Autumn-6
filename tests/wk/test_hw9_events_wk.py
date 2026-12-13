"""The supplementary exchange must actually fill, reconcile and close twice identically."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_desk_and_news_round_trips_match_the_exchange_and_preserve_the_grant():
    expected = json.loads((ROOT / "artifacts/wk/supplementary_events.json").read_text())
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, "scripts/hw9_events_wk.py"], cwd=ROOT, check=True,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(["engine", "."])},
            capture_output=True, text=True, timeout=30,
        )
        run = json.loads(result.stdout)
        assert run == expected
        assert run["acknowledgements"] == len(run["fills"]) == 4
        assert [o["source"] for o in run["orders"][:2]] == ["desk", "news"]
        assert run["opened"]["AAPL"] - run["grant"]["AAPL"] == 1
        assert run["opened"]["AMD"] - run["grant"]["AMD"] == 5
        notional = sum(f["price"] * f["qty"] for f in run["fills"])
        assert run["taker_fees"] == pytest.approx(notional * 0.0005)
        assert run["maker_rebates"] == 0
        assert run["net_pnl"] == pytest.approx(-0.6 - run["taker_fees"])
        assert run["blocked"] == "kill switch" and run["kill_source"] == "human"
        assert run["own_positions_flat"] and run["grant_preserved"] and run["session_closed"]
        assert all(run["exchange_checks"].values())
