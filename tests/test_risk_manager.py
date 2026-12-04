"""One test (at least) per guard in team/risk.py — the Phase 3 evidence.

Every test drives RiskManager with a fake clock and asserts BOTH the trigger
and the resulting behaviour (blocked / cut / reduce-only / flatten order /
kill on / kill off). Run:  PYTHONPATH=engine:. pytest tests/test_risk_manager.py -v
"""
from __future__ import annotations

import pytest

from team.risk import PRIMARY, RiskLimits, RiskManager


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def make(**kw) -> tuple[RiskManager, Clock]:
    clk = Clock()
    rm = RiskManager(RiskLimits(**kw), clock=clk)
    rm.on_connect(PRIMARY)
    for sym, px in (("AAPL", 100.0), ("MSFT", 400.0), ("NVDA", 50.0)):
        rm.on_quote(PRIMARY, sym, px - 0.05, px + 0.05, px)
    return rm, clk


def pos(primary: dict | None = None, **venues: dict) -> dict:
    out = {PRIMARY: primary or {}}
    out.update(venues)
    return out


# ── hard limits (checked BEFORE the order is emitted) ────────────────────────
def test_limit_max_position_shares_cuts_the_order_and_never_blocks_a_reduction():
    rm, _ = make(max_pos_shares=200, max_pos_usd=1e9)
    d = rm.check(PRIMARY, "NVDA", "buy", 50, 50.0, pos({"NVDA": 180}))
    assert d.qty == 20 and "max position 200 shares" in d.reason      # 180 + 20 = the cap
    d = rm.check(PRIMARY, "NVDA", "buy", 50, 50.0, pos({"NVDA": 200}))
    assert d.qty == 0                                                # at the cap: nothing is sent
    d = rm.check(PRIMARY, "NVDA", "sell", 50, 50.0, pos({"NVDA": 250}))
    assert d.qty == 50 and d.reason == ""                            # over the cap: selling is fine


def test_limit_session_open_position_limit_is_split_over_the_team_seats():
    rm, _ = make(max_pos_shares=200, max_pos_usd=1e9)
    rm.on_event(PRIMARY, "SESSION_OPEN", {"scenario": {"position_limit": 400,
                                                        "config": {"LULD_BAND_PCT": 0.08}}})
    assert rm.pos_cap == 100                                         # 400 / 4 seats
    assert rm.check(PRIMARY, "NVDA", "buy", 150, 50.0, pos()).qty == 100


def test_limit_max_position_notional():
    rm, _ = make(max_pos_usd=30_000)
    d = rm.check(PRIMARY, "MSFT", "buy", 100, 400.0, pos({"MSFT": 50}))   # $20k held
    assert d.qty == 25 and "$30,000" in d.reason                     # $10k left / $400


def test_limit_gross_notional_counts_every_venue_of_the_seat():
    rm, _ = make(max_gross_usd=135_000, max_pos_usd=1e9, max_pos_shares=10_000,
                 max_net_usd=1e9, max_gross_shares=10_000, max_order_shares=10_000)
    held = pos({"AAPL": 600}, **{"feed-8767": {"MSFT": 150}})        # $60k + $60k = $120k gross
    d = rm.check("feed-8767", "NVDA", "buy", 1000, 50.0, held)
    assert d.qty == 300 and "max gross $135,000" in d.reason         # $15k left / $50


def test_limit_gross_shares():
    rm, _ = make(max_gross_shares=900, max_pos_shares=1000, max_pos_usd=1e9, max_gross_usd=1e9,
                 max_net_usd=1e9)
    d = rm.check(PRIMARY, "NVDA", "buy", 100, 50.0, pos({"AAPL": 200, "MSFT": 0, "NVDA": 150},
                                                       **{"v": {"AAPL": 500}}))
    assert d.qty == 50 and "900 shares" in d.reason                  # 850 held seat-wide


def test_limit_net_notional_long_and_short():
    rm, _ = make(max_net_usd=100_000, max_gross_usd=1e9, max_pos_usd=1e9, max_pos_shares=10_000,
                 max_gross_shares=10_000, max_order_shares=10_000)
    held = pos({"AAPL": 900})                                        # +$90k net
    assert rm.check(PRIMARY, "NVDA", "buy", 1000, 50.0, held).qty == 200     # $10k / $50
    held = pos({"AAPL": -900})                                       # -$90k net
    assert rm.check(PRIMARY, "NVDA", "sell", 1000, 50.0, held).qty == 200
    assert rm.check(PRIMARY, "NVDA", "buy", 1000, 50.0, held).qty == 1000    # cuts the short: fine


def test_limit_max_order_size():
    rm, _ = make(max_order_shares=200, max_pos_usd=1e9, max_pos_shares=10_000)
    d = rm.check(PRIMARY, "NVDA", "buy", 450, 50.0, pos())
    assert d.qty == 200 and "max order" in d.reason


def test_limit_orders_in_flight_count_so_two_fast_orders_cannot_breach():
    rm, clk = make(max_pos_shares=100, max_pos_usd=1e9)
    d = rm.check(PRIMARY, "NVDA", "buy", 80, 50.0, pos())
    rm.on_order_sent(PRIMARY, "NVDA", "buy", d.qty, 50.0)
    assert rm.check(PRIMARY, "NVDA", "buy", 80, 50.0, pos()).qty == 20       # fill not in yet
    clk.advance(rm.limits.in_flight_ttl_s + 0.1)
    rm.tick()
    assert rm.check(PRIMARY, "NVDA", "buy", 80, 50.0, pos()).qty == 80       # the IOC died


def test_limit_luld_collar_from_session_open():
    rm, _ = make()
    rm.on_event(PRIMARY, "SESSION_OPEN", {"scenario": {"config": {"LULD_BAND_PCT": 0.08}}})
    # band 8 % - 0.5 % margin around the ref 100: [92.5, 107.5]
    assert rm.check(PRIMARY, "AAPL", "buy", 5, 108.0, pos(), ask=None, bid=None).qty == 0
    assert rm.check(PRIMARY, "AAPL", "sell", 5, 92.0, pos({"AAPL": 5})).qty == 0
    assert rm.check(PRIMARY, "AAPL", "buy", 5, 100.05, pos()).qty == 5
    assert rm.n_blocked.get("LULD collar") == 2


def test_limit_fat_finger_against_the_touch():
    rm, _ = make()
    assert rm.check(PRIMARY, "AAPL", "buy", 5, 102.5, pos(), bid=99.95, ask=100.05).qty == 0
    assert rm.check(PRIMARY, "AAPL", "buy", 5, 100.30, pos(), bid=99.95, ask=100.05).qty == 5


# ── stop-loss ────────────────────────────────────────────────────────────────
def test_position_stop_flattens_our_fills_on_a_cheap_venue_never_the_grant():
    rm, clk = make(pos_stop_pct=0.03)
    v = "feed-8767"
    rm.on_event(v, "FEE_SCHEDULE", {"taker": 0.0007})
    rm.on_quote(v, "AAPL", 99.95, 100.05)
    rm.on_fill(v, "AAPL", "buy", 40, 100.0, 2.8)                     # we bought 40 (plus a grant of 4)
    rm.tick()
    assert not rm.flatten                                            # flat market: nothing
    rm.on_quote(v, "AAPL", 96.40, 96.50)                             # -3.5 %
    rm.tick()
    orders = rm.flatten_orders()
    assert [(o.venue, o.side, o.qty) for o in orders] == [(v, "sell", 40)]   # ours, not 44
    assert orders[0].price == pytest.approx(96.40 * (1 - rm.limits.flatten_slip))
    # the symbol is now reduce-only: a new buy is refused, a sell goes through
    assert rm.check(v, "AAPL", "buy", 10, 96.5, pos(**{v: {"AAPL": 44}})).qty == 0
    assert rm.check(v, "AAPL", "sell", 10, 96.4, pos(**{v: {"AAPL": 44}})).qty == 10
    assert rm.flatten_orders() == []                                 # one try per flatten_gap_s
    clk.advance(rm.limits.flatten_gap_s)
    assert len(rm.flatten_orders()) == 1                             # IOC missed: try again
    rm.on_fill(v, "AAPL", "sell", 40, 96.4)
    clk.advance(rm.limits.flatten_gap_s)
    assert rm.flatten_orders() == [] and not rm.flatten              # flat: done
    clk.advance(rm.limits.pos_stop_cooloff_s)
    rm.tick()
    assert rm.check(v, "AAPL", "buy", 10, 96.5, pos()).qty == 10     # cool-off over


def test_position_stop_on_a_dear_venue_freezes_instead_of_crossing():
    rm, _ = make(pos_stop_pct=0.03)
    rm.on_event(PRIMARY, "FEE_SCHEDULE", {"taker": 0.04})            # the 400 bp primary
    rm.on_fill(PRIMARY, "NVDA", "buy", 50, 50.0)
    rm.on_quote(PRIMARY, "NVDA", 48.0, 48.1)                         # -3.9 %, -$97
    rm.tick()
    assert rm.flatten_orders() == []                                 # crossing 4 % to save 3 %: no
    assert rm.check(PRIMARY, "NVDA", "buy", 10, 48.1, pos({"NVDA": 50})).qty == 0
    assert "position stop" in rm.sym_reduce["NVDA"][1]


def test_position_stop_ignores_a_tiny_position():
    rm, clk = make(pos_stop_pct=0.03, pos_stop_min_usd=25.0)
    rm.on_fill(PRIMARY, "NVDA", "buy", 1, 50.0)
    clk.advance(10)                                                  # a slow slide, not a gap
    rm.on_quote(PRIMARY, "NVDA", 45.0, 45.1, 45.05)                  # -10 % but -$5
    rm.tick()
    assert not rm.flatten and "NVDA" not in rm.sym_reduce


def test_session_soft_stop_goes_reduce_only():
    rm, clk = make(session_soft_stop=0.01, session_hard_stop=0.02)
    rm.set_start_nw(100_000)
    rm.on_fill(PRIMARY, "AAPL", "buy", 200, 100.0)
    clk.advance(10)
    rm.on_quote(PRIMARY, "AAPL", 94.4, 94.6, 94.5)                   # -$1,100 = -1.1 %
    rm.tick()
    assert rm.reduce_only and not rm.killed
    held = pos({"AAPL": 200})
    assert rm.check(PRIMARY, "MSFT", "buy", 5, 400.0, held).qty == 0
    assert rm.check(PRIMARY, "AAPL", "sell", 50, 94.4, held).qty == 50


def test_session_hard_stop_trips_the_kill_switch_and_flattens():
    rm, clk = make(session_soft_stop=0.01, session_hard_stop=0.02, pos_stop_pct=0.5)
    rm.set_start_nw(100_000)
    rm.on_fill(PRIMARY, "AAPL", "buy", 200, 100.0)
    clk.advance(10)
    rm.on_quote(PRIMARY, "AAPL", 88.9, 89.1, 89.0)                   # -$2,200 = -2.2 %
    rm.tick()
    assert rm.killed and rm.kill_flatten and "session stop" in rm.kill_reason
    o = rm.flatten_orders()
    assert [(x.symbol, x.side, x.qty) for x in o] == [("AAPL", "sell", 200)]
    held = pos({"AAPL": 200})
    assert rm.check(PRIMARY, "AAPL", "sell", 200, o[0].price, held, purpose="flatten").qty == 200
    assert rm.check(PRIMARY, "AAPL", "sell", 200, 88.9, held).qty == 0      # strategy: nothing
    assert rm.check(PRIMARY, "MSFT", "buy", 1, 400.0, held, purpose="flatten").qty == 0  # adds risk


# ── kill switch ──────────────────────────────────────────────────────────────
def test_kill_switch_manual_blocks_every_order():
    rm, _ = make()
    rm.kill("desk says stop", source="human")
    for sym, side, px in (("AAPL", "buy", 100.0), ("AAPL", "sell", 100.0), ("MSFT", "buy", 400.0)):
        assert rm.check(PRIMARY, sym, side, 1, px, pos({"AAPL": 10})).qty == 0
    assert rm.check("feed-8767", "AAPL", "buy", 1, 100.0, pos()).qty == 0
    rm.reset()
    assert rm.check(PRIMARY, "AAPL", "buy", 1, 100.0, pos()).qty == 1


def test_kill_switch_human_kill_file_mid_session(tmp_path):
    clk = Clock()
    rm = RiskManager(RiskLimits(), kill_file=tmp_path / "KILL_t3",
                     reset_file=tmp_path / "RESET_t3", clock=clk)
    rm.tick()
    assert not rm.killed
    (tmp_path / "KILL_t3").write_text("flatten\n")                   # a human, mid-session
    clk.advance(1.0)
    rm.tick()
    assert rm.killed and rm.kill_source == "human" and rm.kill_flatten
    (tmp_path / "KILL_t3").unlink()
    clk.advance(1.0)
    rm.tick()
    assert not rm.killed


def test_kill_switch_reset_file_clears_an_automatic_kill(tmp_path):
    clk = Clock()
    rm = RiskManager(RiskLimits(), kill_file=tmp_path / "K", reset_file=tmp_path / "R", clock=clk)
    rm.kill("session stop")
    clk.advance(5)
    rm.tick()
    assert rm.killed                                                 # latched: no auto-clear
    (tmp_path / "R").touch()
    clk.advance(1)
    rm.tick()
    assert not rm.killed and not (tmp_path / "R").exists()           # consumed


def test_kill_switch_auto_on_error_rate():
    rm, clk = make(reject_min=6, reject_rate=0.25)
    for i in range(10):
        rm.on_order_sent(PRIMARY, "AAPL", "buy", 1, 100.0)
    for i in range(5):
        rm.on_reject(PRIMARY, "INVALID_PRICE", "bad", None)
    assert not rm.killed                                             # 5 < reject_min
    rm.on_reject(PRIMARY, "INVALID_PRICE", "bad", None)
    assert rm.killed and "error rate" in rm.kill_reason


def test_kill_switch_error_rate_ignores_halt_and_short_brakes():
    rm, _ = make(reject_min=3, reject_rate=0.1)
    rm.on_order_sent(PRIMARY, "AAPL", "sell", 1, 100.0)
    for _ in range(5):
        rm.on_reject(PRIMARY, "SYMBOL_HALTED", "AAPL trading is halted. Resume in 30s", "AAPL")
        rm.on_reject(PRIMARY, "SSR_RESTRICTED", "no short", None)
    assert not rm.killed


def test_kill_switch_auto_on_disconnect_and_clears_once_stable():
    rm, clk = make(disconnect_kill_s=30, stable_s=30)
    rm.on_disconnect(PRIMARY)
    clk.advance(29)
    rm.tick()
    assert not rm.killed
    clk.advance(2)
    rm.tick()
    assert rm.killed and rm.kill_auto_clear and "disconnected" in rm.kill_reason
    rm.on_connect(PRIMARY)
    clk.advance(10)
    rm.tick()
    assert rm.killed                                                 # not stable yet
    clk.advance(21)
    rm.tick()
    assert not rm.killed


def test_kill_switch_auto_on_a_flapping_link():
    rm, clk = make(flap_count=4, flap_window_s=300)
    for _ in range(4):
        rm.on_disconnect(PRIMARY)
        clk.advance(5)
        rm.on_connect(PRIMARY)
        clk.advance(20)
    assert rm.killed and "flapping" in rm.kill_reason


def test_kill_switch_survives_a_new_session():
    rm, _ = make()
    rm.kill("human", source="human")
    rm.on_event(PRIMARY, "SESSION_PREOPEN", {})
    assert rm.killed


# ── halts, re-entry, shocks, reject storms ───────────────────────────────────
def test_halt_blocks_until_resume_then_re_enters_deliberately():
    rm, clk = make(reentry_delay_s=5, reentry_ramp_s=30, reentry_size_frac=0.5)
    rm.on_event(PRIMARY, "TRADING_HALT", {"symbol": "AAPL", "duration": 300, "reason": "velocity"})
    for _ in range(50):                                              # a strategy that keeps asking
        assert rm.check(PRIMARY, "AAPL", "buy", 10, 100.0, pos()).qty == 0
    assert rm.check(PRIMARY, "MSFT", "buy", 1, 400.0, pos()).qty == 1   # other symbols trade
    clk.advance(60)
    rm.on_event(PRIMARY, "TRADING_RESUMED", {"symbol": "AAPL"})
    assert rm.check(PRIMARY, "AAPL", "buy", 10, 100.0, pos()).reason == "re-entry wait"
    clk.advance(5)
    rm.on_quote(PRIMARY, "AAPL", 97.0, 99.0)                         # 2 % wide: still discovering
    assert rm.check(PRIMARY, "AAPL", "buy", 10, 99.0, pos()).reason == "re-entry book"
    rm.on_quote(PRIMARY, "AAPL", 98.9, 99.0)
    d = rm.check(PRIMARY, "AAPL", "buy", 10, 99.0, pos())
    assert d.qty == 5 and "ramp" in d.reason                         # half size
    assert rm.check(PRIMARY, "AAPL", "sell", 10, 98.9, pos({"AAPL": 20})).qty == 10   # exits: full
    clk.advance(25)
    assert rm.check(PRIMARY, "AAPL", "buy", 10, 99.0, pos()).qty == 10


def test_halt_that_lapses_without_a_resume_still_gets_the_re_entry_gate():
    rm, clk = make()
    rm.on_event(PRIMARY, "TRADING_HALT", {"symbol": "AAPL", "duration": 20})
    clk.advance(21.5)                                                # resume message lost
    assert rm.check(PRIMARY, "AAPL", "buy", 10, 100.0, pos()).reason == "re-entry wait"


def test_halt_reject_marks_the_symbol_halted_without_retries():
    rm, clk = make()
    rm.on_reject(PRIMARY, "SYMBOL_HALTED", "AAPL trading is halted. Resume in 42s", "AAPL")
    clk.advance(40)
    assert rm.check(PRIMARY, "AAPL", "buy", 1, 100.0, pos()).reason == "halted"
    clk.advance(3.5)
    assert rm.check(PRIMARY, "AAPL", "buy", 1, 100.0, pos()).reason == "re-entry wait"


def test_market_halt_is_per_venue():
    rm, clk = make()
    rm.on_event(PRIMARY, "MARKET_HALT", {"level": 1, "duration": 900})
    assert rm.check(PRIMARY, "MSFT", "buy", 1, 400.0, pos()).reason == "halted"
    rm.on_quote("feed-8767", "MSFT", 399.9, 400.1)
    assert rm.check("feed-8767", "MSFT", "buy", 1, 400.0, pos()).qty == 1   # its own breakers
    rm.on_event(PRIMARY, "MARKET_RESUMED", {"level": 1})
    clk.advance(rm.limits.reentry_ramp_s)
    assert rm.check(PRIMARY, "MSFT", "buy", 1, 400.0, pos()).qty == 1


def test_repeat_reject_blocks_the_symbol_no_reject_storm():
    rm, clk = make(dup_reject_block_s=10)
    rm.on_reject(PRIMARY, "INSUFFICIENT_FUNDS", "no cash", "AAPL")
    assert rm.check(PRIMARY, "AAPL", "buy", 1, 100.0, pos()).qty == 1  # one reject: fine
    rm.on_reject(PRIMARY, "INSUFFICIENT_FUNDS", "no cash", "AAPL")
    assert rm.check(PRIMARY, "AAPL", "buy", 1, 100.0, pos()).reason == "repeat reject"
    clk.advance(10.1)
    assert rm.check(PRIMARY, "AAPL", "buy", 1, 100.0, pos()).qty == 1


def test_shock_event_puts_the_affected_symbols_in_reduce_only():
    rm, clk = make(shock_window_s=60)
    rm.on_event(PRIMARY, "SHOCK", {"shock_id": "tech_crash", "affected": ["AAPL", "NVDA"],
                                   "prices": {"AAPL": 90.0, "NVDA": 44.0}})
    assert rm.check(PRIMARY, "AAPL", "buy", 10, 100.0, pos()).qty == 0
    assert rm.check(PRIMARY, "AAPL", "sell", 10, 99.95, pos({"AAPL": 30})).qty == 10
    assert rm.check(PRIMARY, "MSFT", "buy", 1, 400.0, pos()).qty == 1   # not affected
    clk.advance(61)
    rm.tick()
    assert rm.check(PRIMARY, "AAPL", "buy", 10, 100.0, pos()).qty == 10


def test_book_gap_counts_as_a_shock_but_a_flash_sized_move_does_not():
    rm, clk = make(gap_pct=0.03)
    clk.advance(1)
    rm.on_quote(PRIMARY, "MSFT", 409.9, 410.1)                       # +2.5 %: a flash, tradeable
    assert "MSFT" not in rm.sym_reduce
    clk.advance(1)
    rm.on_quote(PRIMARY, "MSFT", 389.9, 390.1)                       # -4.9 % in one update: a gap
    assert "gap" in rm.sym_reduce["MSFT"][1]
    assert rm.check(PRIMARY, "MSFT", "buy", 1, 390.1, pos()).qty == 0


def test_new_session_resets_stops_and_halts():
    rm, _ = make()
    rm.on_event(PRIMARY, "TRADING_HALT", {"symbol": "AAPL", "duration": 300})
    rm.reduce_only = True
    rm.on_fill(PRIMARY, "AAPL", "buy", 5, 100.0)
    rm.on_event(PRIMARY, "SESSION_PREOPEN", {})
    assert not rm.reduce_only and not rm.books and not rm.halted(PRIMARY, "AAPL")


def test_limits_from_env():
    lim = RiskLimits.from_env({"RISK_MAX_GROSS_USD": "120000", "RISK_MAX_POS_SHARES": "150"})
    assert lim.max_gross_usd == 120_000.0 and lim.max_pos_shares == 150
