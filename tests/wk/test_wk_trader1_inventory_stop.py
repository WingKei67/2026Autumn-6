"""Trader-level protective exits on provenance lots (team/inventory_risk_wk.py integration)."""
import asyncio
import json

import pytest

from arena import Signal
from team.inventory_risk_wk import ENDOWMENT, LEGACY, RESTORED, STRATEGY
from tests.wk.test_wk_trader1_integration import make, book


def seat(qty=28, cat=RESTORED, anchor=836.36, ref=635.0, week=6):
    t, b = make()
    t.on_event('WEEK_CHANGED', '', {'week': week})
    b.portfolio.positions['NFLX'] = qty
    b.ledger.positions['NFLX'] = qty
    b.ledger.avg_entry['NFLX'] = anchor
    t.risk.add('NFLX', qty, cat, anchor)
    b.market.update_book(book('NFLX', ref)); t._refs['NFLX'] = ref
    return t, b


def sent_list(b):
    out = []
    async def send(msg): out.append(msg)
    b._send = send
    return out


def test_restored_core_exits_without_a_plan():
    t, b = seat()
    assert not t.plans
    sig = t.on_tick(b.market, b.portfolio)
    assert (sig.side, sig.symbol, sig.quantity) == ('sell', 'NFLX', 28) and .93 * 635 < sig.price < 635
    assert t._purpose['NFLX'] == 'exit'


@pytest.mark.parametrize('cat', [ENDOWMENT, LEGACY, 'IPO'])
def test_initial_inventory_is_not_stop_liquidated_by_default(cat):
    t, b = seat(cat=cat)
    assert t.on_tick(b.market, b.portfolio) is None and not t.risk.exits


def test_cold_start_without_state_adopts_legacy_at_mark_no_liquidation():
    """Decision 2: historical basis above market is not a reason to sell on restart."""
    t, b = make()
    t.on_event('WEEK_CHANGED', '', {'week': 0})
    b.portfolio.positions.update(NFLX=28, NVDA=29, TSLA=28)
    for s, px in (('NFLX', 658.52), ('NVDA', 136.71), ('TSLA', 276.38)):
        b.market.update_book(book(s, px)); t._refs[s] = px
    b.ledger.positions.update(NFLX=28, NVDA=29, TSLA=28)
    b.ledger.avg_entry.update(NFLX=836.36, NVDA=157.52, TSLA=306.42)
    assert t.on_tick(b.market, b.portfolio) is None
    assert {l.cat for ls in t.risk.lots.values() for l in ls} == {LEGACY}
    assert t.risk.lots['NFLX'][0].anchor == 658.52 and not t.risk.exits and not t.risk.uncertain


def test_partial_fill_reconnect_and_recovery_keep_exit_latched():
    t, b = seat()
    t.on_tick(b.market, b.portfolio)
    t.risk.on_sell_fill('NFLX', 21, 'exit')
    b.portfolio.positions['NFLX'] = 7; b.ledger.positions['NFLX'] = 7
    t.on_reconnect()
    b.market.update_book(book('NFLX', 840.0)); t._refs['NFLX'] = 840.0     # above trigger and anchor
    sig = t.on_tick(b.market, b.portfolio)
    assert sig.quantity == 7 and sig.side == 'sell'


@pytest.mark.parametrize('blocked', ['resync', 'halt', 'pending_entry', 'inflight'])
def test_exit_obeys_reconciliation_and_execution_guards(blocked):
    t, b = seat()
    if blocked == 'resync': b._resync = True
    if blocked == 'halt': t._halted_symbols.add('NFLX')
    if blocked == 'pending_entry': b._entry_from_board.add('NFLX')
    if blocked == 'inflight': t._inflight['NFLX'] = ['sell', 28, 0]
    assert t.on_tick(b.market, b.portfolio) is None


def test_exit_sells_above_gross_cap_and_blocks_rebuy():
    t, b = seat()
    sig = t.on_tick(b.market, b.portfolio)
    out = sent_list(b)
    t._purpose['NFLX'] = 'plan_restore'
    asyncio.run(b._place_order(Signal(symbol='NFLX', side='buy', quantity=1, price=635)))
    assert not out
    b.portfolio.positions['META'] = 150; t._refs['META'] = 600
    t._purpose['NFLX'] = 'exit'
    asyncio.run(b._place_order(sig))
    assert len(out) == 1 and out[0].quantity == 28 and out[0].side == 'sell'


def test_week_zero_allows_only_exit_reductions():
    t, b = seat()
    t.on_event('WEEK_CHANGED', '', {'week': 0})
    out = sent_list(b)
    b.portfolio.positions['AAPL'] = 5; t.risk.add('AAPL', 5, LEGACY, 150.0)
    b.market.update_book(book('AAPL', 150.0)); t._refs['AAPL'] = 150.0
    asyncio.run(b._place_order(Signal(symbol='AAPL', side='sell', quantity=1, price=149)))
    assert not out
    sig = t.on_tick(b.market, b.portfolio)
    asyncio.run(b._place_order(sig))
    assert len(out) == 1 and out[0].symbol == 'NFLX' and out[0].quantity == 28


@pytest.mark.parametrize('guard', ['stale', 'auction', 'resync', 'halt'])
def test_exit_does_not_bypass_other_outbound_guards(guard):
    t, b = seat()
    sig = t.on_tick(b.market, b.portfolio)
    if guard == 'stale': b._snapshot_at = 0
    if guard == 'auction': b.auction = True
    if guard == 'resync': b._resync = True
    if guard == 'halt': t._halted_symbols.add('NFLX')
    out = sent_list(b)
    asyncio.run(b._place_order(sig))
    assert not out


def test_grant_onto_pending_exit_is_endowment_and_kept():
    t, b = seat()
    t.on_tick(b.market, b.portfolio)
    b.portfolio.positions['NFLX'] = 32
    b._between_sessions = True
    b._reconcile_risk()
    assert t.risk.qty('NFLX', (ENDOWMENT,)) == 4 and t.risk.remaining('NFLX') == 28
    t.risk.on_sell_fill('NFLX', 28, 'exit'); b.portfolio.positions['NFLX'] = 4
    assert t.on_tick(b.market, b.portfolio) is None and t.risk.qty('NFLX') == 4


def test_after_exit_only_fresh_event_plan_may_buy_and_no_reaction_bids():
    t, b = seat()
    b.market.update_book(book('TSLA', 300.0)); t._refs['TSLA'] = 300.0
    t.on_tick(b.market, b.portfolio)
    t.risk.on_sell_fill('NFLX', 28, 'exit'); b.portfolio.positions.pop('NFLX')
    out = sent_list(b)
    for purpose in ('react', 'resume', 'plan_restore'):
        t._purpose['NFLX'] = purpose
        asyncio.run(b._place_order(Signal(symbol='NFLX', side='buy', quantity=1, price=636)))
    assert not out
    t._unanswered = [(0, {'NFLX'}), (1, {'TSLA'})]; t._venue_tick = 100
    assert t._react(b.market, b.portfolio).symbol == 'TSLA'
    t._resume_pending = {'NFLX', 'TSLA'}
    assert t._resumption_order(b.market, b.portfolio).symbol == 'TSLA'
    t._mids['NFLX'] = 635.0; t.now = lambda: t.risk.exited_at['NFLX'] + 10
    t.on_event('CALENDAR_EVENT', '', {'pct': 0.06, 'affected': ['NFLX'], 'ramp_ticks': 15,
                                      'overshoot': 1.3, 'tick': 200})
    assert 'NFLX' in t.plans and all('NFLX' not in s for _, s in t._unanswered[2:])
    t._purpose['NFLX'] = 'plan_entry'
    asyncio.run(b._place_order(Signal(symbol='NFLX', side='buy', quantity=1, price=636)))
    assert len(out) == 1 and out[0].side == 'buy'                # fresh, validated event entry


def test_stopped_flat_symbol_cannot_be_shorted():
    t, b = make('event2', enable_short=True)
    t.on_event('WEEK_CHANGED', '', {'week': 6})
    t.risk.exited_at['NFLX'] = 1.0; t._shorts_allowed = True
    b.market.update_book(book('NFLX', 635.0)); t._refs['NFLX'] = 635.0
    out = sent_list(b)
    asyncio.run(b._place_order(Signal(symbol='NFLX', side='sell', quantity=5, price=634.0)))
    assert not out


def test_trigger_drops_plans_and_pending_exit_symbol_gets_no_new_plan():
    t, b = seat()
    from week2.week02_alpha_bot import Plan
    t.plans['NFLX'] = Plan('NFLX', 'fade', 635.0, -0.04, 1.3, t.now(), 15.0, state='restore')
    t.on_tick(b.market, b.portfolio)
    assert 'NFLX' not in t.plans
    t.on_event('CALENDAR_EVENT', '', {'pct': -0.04, 'affected': ['NFLX'], 'tick': 10})
    assert 'NFLX' not in t.plans


def test_halt_resume_exit_is_the_post_resume_order():
    t, b = seat()
    t.on_event('TRADING_HALT', '', {'symbol': 'NFLX'})
    assert t.on_tick(b.market, b.portfolio) is None and 'NFLX' in t.risk.exits
    t.on_event('TRADING_RESUMED', '', {'symbol': 'NFLX'})
    sig = t.on_tick(b.market, b.portfolio)
    assert (sig.side, sig.quantity) == ('sell', 28)
    out = sent_list(b); asyncio.run(b._place_order(sig))
    assert len(out) == 1 and 'NFLX' in t._resume_sent


def test_torn_post_halt_book_is_not_crossed():
    t, b = seat()
    b.market.update_book(book('NFLX', 700.0))
    sig = t.on_tick(b.market, b.portfolio)
    assert sig is None or sig.symbol != 'NFLX'
    assert 'NFLX' in t.risk.exits


def test_risk_state_persisted_by_bot_and_restored_by_new_process():
    t, b = seat()
    t.on_tick(b.market, b.portfolio)
    t.risk.on_sell_fill('NFLX', 10, 'exit'); t.risk.save()
    saved = json.loads(t.risk.path.read_text())
    assert saved['exits']['NFLX']['sold'] == 10
    t2, b2 = make()                                              # "restart": new objects, same STATE_DIR
    assert t2.risk.had_state and t2.risk.remaining('NFLX') == 18


def test_strategy_budget_limits_entry_size():
    t, b = make()
    t.on_event('WEEK_CHANGED', '', {'week': 6})
    t.risk.cfg.budget_frac = 0.0001                               # $17.50 of stop risk
    b.market.update_book(book('AAPL', 200.0)); t._refs['AAPL'] = 200.0
    out = sent_list(b)
    t._purpose['AAPL'] = 'plan_entry'; t.plans.clear()
    asyncio.run(b._place_order(Signal(symbol='AAPL', side='buy', quantity=50, price=200.0)))
    assert len(out) == 1 and out[0].quantity == 5                 # 17.5 // (200 x 1.5%)
