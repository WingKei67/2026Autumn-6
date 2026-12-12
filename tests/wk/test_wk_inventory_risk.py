"""Unit tests: provenance lots, category policies, persistent exit state machine, reconciliation."""
import json

import pytest

from team.inventory_risk_wk import (ENDOWMENT, IPO, LEGACY, OFF, RESTORED, STRATEGY, InventoryRisk,
                                 RiskConfig)


class Clock:
    t = 1000.0
    def __call__(self): return self.t


def mk(tmp_path=None, spec=None, clock=None):
    r = InventoryRisk(RiskConfig.build(spec), tmp_path / 'risk.json' if tmp_path else None,
                      clock=clock or Clock())
    r.load()
    return r


def test_defaults_protect_active_risk_only():
    pol = RiskConfig.build().policies
    assert (pol[STRATEGY].kind, pol[STRATEGY].pct) == ('fixed', 0.015)
    assert (pol[RESTORED].kind, pol[RESTORED].pct) == ('fixed', 0.015)
    assert all(pol[c].kind == 'none' for c in (ENDOWMENT, IPO, LEGACY))


@pytest.mark.parametrize('cat,fires', [(RESTORED, True), (STRATEGY, True), (ENDOWMENT, False),
                                       (LEGACY, False), (IPO, False)])
def test_category_policy(cat, fires):
    r = mk()
    r.add('NFLX', 10, cat, 100.0)
    assert bool(r.evaluate({'NFLX': 98.0})) is fires


def test_trigger_latches_through_recovery_and_partial_fills():
    r = mk()
    r.add('NFLX', 24, RESTORED, 836.36)
    assert r.evaluate({'NFLX': 823.0}) == ['NFLX'] and r.remaining('NFLX') == 24
    r.evaluate({'NFLX': 900.0})                                  # recovery: still pending
    assert r.remaining('NFLX') == 24
    r.on_sell_fill('NFLX', 10, 'exit')
    assert r.remaining('NFLX') == 14 and 'NFLX' in r.exits
    r.on_sell_fill('NFLX', 14, 'exit')
    assert 'NFLX' not in r.exits and 'NFLX' in r.exited_at and r.qty('NFLX') == 0


def test_exit_sells_only_triggered_category():
    r = mk()
    r.add('NFLX', 4, ENDOWMENT, 640.0)
    r.add('NFLX', 24, RESTORED, 836.36)
    r.evaluate({'NFLX': 635.0})
    assert r.remaining('NFLX') == 24 and r.exits['NFLX']['cats'] == [RESTORED]
    r.on_sell_fill('NFLX', 24, 'exit')
    assert r.qty('NFLX') == 4 and r.qty('NFLX', (ENDOWMENT,)) == 4


def test_vol_policy_uses_history_with_floor_and_cap():
    r = mk(spec={ENDOWMENT: {'kind': 'vol', 'k': 3, 'horizon': 300, 'lo': .015, 'hi': .10}})
    r.add('X', 10, ENDOWMENT, 100.0)
    assert not r.evaluate({'X': 95.0})                           # no history: widest 10% band
    for i in range(80):
        r.note_ref('X', 100.0 * (1.0001 if i % 2 else 0.9999))   # ~1bp/tick -> floor 1.5%
    assert r.sigma('X') is not None and r.evaluate({'X': 98.4}) == ['X']


def test_time_policy_requires_continuous_loss():
    c = Clock()
    r = mk(spec={LEGACY: {'kind': 'time', 'pct': .01, 'hold_s': 300}}, clock=c)
    r.add('X', 10, LEGACY, 100.0)
    assert not r.evaluate({'X': 98.0})
    c.t += 200; assert not r.evaluate({'X': 99.5})              # back above: timer resets
    c.t += 200; assert not r.evaluate({'X': 98.0})
    c.t += 301; assert r.evaluate({'X': 98.0}) == ['X']


def test_off_config_never_triggers():
    r = mk(spec=OFF)
    r.add('X', 10, STRATEGY, 100.0)
    assert not r.evaluate({'X': 1.0}) and r.budget_room({}, 175_000) > 1e6


def test_persistence_round_trip_and_atomic_file(tmp_path):
    c = Clock()
    r = mk(tmp_path, clock=c)
    r.add('NFLX', 50, RESTORED, 836.36)
    r.evaluate({'NFLX': 820.0}); r.on_sell_fill('NFLX', 25, 'exit'); r.save()
    assert not (tmp_path / 'risk.tmp').exists()
    r2 = mk(tmp_path, clock=c)
    assert r2.had_state and r2.remaining('NFLX') == 25 and r2.qty('NFLX') == 25
    r2.evaluate({'NFLX': 900.0})
    assert r2.remaining('NFLX') == 25                            # recovery after restart: not forgotten


@pytest.mark.parametrize('content', ['{not json', json.dumps({'schema': 99}),
                                     json.dumps({'schema': 1, 'lots': {'X': [{'cat': 'BAD', 'qty': 1,
                                                 'anchor': 1, 'opened': 0}]}, 'exits': {}, 'exited_at': {}})])
def test_corrupt_state_blocks_entries_but_not_exits(tmp_path, content):
    (tmp_path / 'risk.json').write_text(content)
    r = mk(tmp_path)
    assert not r.state_ok
    assert r.entry_block('X', 'plan_entry', 1e12) == 'risk state unreadable this session'
    r.reconcile({'X': 10}, {'X': 100.0})
    assert r.qty('X', (LEGACY,)) == 10
    r.new_session()
    assert r.state_ok


def test_first_adoption_is_legacy_at_mark_not_historical_basis():
    r = mk()                                                    # no saved state
    r.reconcile({'NFLX': 28, 'NVDA': 29}, {'NFLX': 658.52, 'NVDA': 136.71})
    assert r.lots['NFLX'][0].cat == LEGACY and r.lots['NFLX'][0].anchor == 658.52
    assert not r.uncertain and not r.evaluate({'NFLX': 600.0, 'NVDA': 100.0})


def test_restart_mismatch_flags_uncertain_blocks_buys_caps_exit(tmp_path):
    r = mk(tmp_path)
    r.add('NFLX', 50, RESTORED, 836.36); r.add('AAPL', 10, LEGACY, 150.0)
    r.evaluate({'NFLX': 820.0}); r.save()
    r2 = mk(tmp_path)
    r2.reconcile({'NFLX': 30, 'AAPL': 14}, {'NFLX': 820.0, 'AAPL': 151.0})
    assert r2.remaining('NFLX') == 30                           # capped by the exchange position
    assert {'NFLX', 'AAPL'} <= r2.uncertain
    assert r2.entry_block('AAPL', 'plan_entry', 1e12) == 'unexplained quantity this session'


def test_between_sessions_excess_is_endowment_and_ipo_hint():
    r = mk()
    r.reconcile({'NFLX': 24}, {'NFLX': 800.0})
    r.reconcile({'NFLX': 28}, {'NFLX': 790.0}, between_sessions=True)
    assert [l.cat for l in r.lots['NFLX']] == [LEGACY, ENDOWMENT] and not r.uncertain
    r.reconcile({'NFLX': 28, 'VLTA': 150}, {'NFLX': 790.0, 'VLTA': 31.0}, hints={'VLTA': (IPO, 30.0)})
    assert r.lots['VLTA'][0].cat == IPO and r.lots['VLTA'][0].anchor == 30.0
    r.reconcile({'NFLX': 33, 'VLTA': 150}, {'NFLX': 790.0, 'VLTA': 31.0})
    assert 'NFLX' in r.uncertain                                # mid-session, unexplained


def test_entry_gate_after_exit_requires_fresh_event_plan():
    c = Clock()
    r = mk(clock=c)
    r.add('NFLX', 24, RESTORED, 836.36); r.evaluate({'NFLX': 820.0})
    assert r.entry_block('NFLX', 'plan_entry', c.t + 1) == 'protective exit pending'
    r.on_sell_fill('NFLX', 24, 'exit')
    done = r.exited_at['NFLX']
    for purpose in ('react', 'resume', 'unknown'):
        assert r.entry_block('NFLX', purpose, done + 1).startswith('after protective exit')
    assert r.entry_block('NFLX', 'plan_entry', done - 1) == 'after protective exit: plan predates the exit'
    assert r.entry_block('NFLX', 'plan_entry', done + 1) is None
    assert r.entry_block('NFLX', 'event2', done + 1) is None


def test_sell_consumption_follows_purpose():
    r = mk()
    r.add('X', 10, LEGACY, 100.0); r.add('X', 5, STRATEGY, 101.0)
    r.on_sell_fill('X', 5, 'derisk')
    assert r.qty('X', (LEGACY,)) == 5 and r.qty('X', (STRATEGY,)) == 5
    r.on_sell_fill('X', 3, 'plan_exit')
    assert r.qty('X', (STRATEGY,)) == 2


def test_strategy_risk_budget_counts_active_lots_only():
    r = mk(spec={'budget_frac': 0.01})
    r.add('X', 100, LEGACY, 100.0)
    assert r.budget_room({'X': 100.0}, 175_000) == pytest.approx(1750.0)
    r.add('Y', 100, STRATEGY, 100.0)
    assert r.budget_room({'X': 100.0, 'Y': 100.0}, 175_000) == pytest.approx(1750.0 - 150.0)
