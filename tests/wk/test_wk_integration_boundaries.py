"""Integration boundaries for Yao Zhao's two bots on develop (added 2026-12-11 with the *_wk port).

Failure modes this guards: Trader 1 silently importing Yiran Shao's team/risk.py or team/ledger.py (same old
names), the trader_1 and trader_3 finale bots being confused, a test or a run writing seat state into the
repository, and the operator script's "one trader bot per machine" guard missing the other finale bot.
"""
import pathlib
import re

import team.risk
import team.trader_finale as trader3_finale
import team.trader_finale_wk as trader1_finale
import team.trader_wk as trader1

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_trader1_uses_its_own_books_risk_and_inventory_modules():
    assert trader1.Ledger.__module__ == "team.ledger_wk"
    assert trader1.acquire_seat_lock.__module__ == "team.risk_wk"
    assert trader1.InventoryRisk.__module__ == "team.inventory_risk_wk"
    assert trader1.Event2Engine.__module__ == "team.event2_wk"
    # the shared risk layer is untouched and still what the week-4..10 / finale bots import
    assert hasattr(team.risk, "RiskManager") and not hasattr(trader1, "RiskManager")


def test_the_two_finale_bots_are_different_modules_on_the_same_shared_risk_layer():
    assert trader1_finale is not trader3_finale
    assert trader1_finale.FinaleBot is not getattr(trader3_finale, "FinaleBot", None)
    assert issubclass(trader1_finale.FinaleRiskManager, team.risk.RiskManager)
    assert trader1_finale.FinaleRiskManager.__module__ == "team.trader_finale_wk"


def test_trader1_seat_state_is_isolated_from_the_repository():
    state = pathlib.Path(trader1.STATE_DIR).resolve()
    assert ROOT / "team" not in state.parents and state != ROOT / "team" / "state"


def _ctl_pattern() -> re.Pattern:
    text = (ROOT / "scripts" / "finale_ctl.sh").read_text()
    pat = re.search(r"^PAT='(.*)'$", text, re.MULTILINE).group(1)
    return re.compile(pat)


def test_operator_script_starts_trader1_and_its_guard_sees_every_finale_bot():
    text = (ROOT / "scripts" / "finale_ctl.sh").read_text()
    assert re.search(r"-m team\.trader_finale_wk\b", text)
    pat = _ctl_pattern()
    for cmd in ("python -m team.trader_finale_wk", "python -m team.trader_finale", "python -m team.trader_w10",
                "python -m team.trader", "python -m team.trader_1", "python -m team.trader_3", "python -m team.trader_wk",
                "python -m team.trader_shipped"):
        assert pat.search(cmd), cmd                     # any of these on the machine blocks a second start
    assert not pat.search("python -m team.trader_finale_wkx")


def test_make_targets_for_the_trader1_finale_bot_and_demo_exist():
    mk = (ROOT / "Makefile").read_text()
    for target in ("finale-wk", "finale-wk-replay", "finale-wk-rehearsal", "demo-wk", "demo-wk-monitor"):
        assert re.search(rf"^{re.escape(target)}:", mk, re.MULTILINE), target
    assert "python -m team.trader_finale_wk" in mk
