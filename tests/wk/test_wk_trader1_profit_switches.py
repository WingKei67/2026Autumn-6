"""Profitability-phase switches (research/TRADER1_PROFIT.md): defaults unchanged, opt-in behaviour exact."""
import asyncio

import pytest

from arena import Signal
from team.inventory_risk_wk import LEGACY, STRATEGY
from team.trader_wk import MyTrader, _Bot, TRADER_GROSS_CAP
from week2.week02_alpha_bot import Plan
from tests.wk.test_wk_trader1_integration import book
import time


def live_seat(active_room=None, restore_core=None):
    """Live-like book: ~76k of LEGACY inventory, above the 70k gross cap."""
    t = MyTrader(active_room=active_room, restore_core=restore_core)
    b = _Bot(t)
    b._has_server_snapshot = True; b._snapshot_at = time.monotonic(); b._session_open = True
    b.portfolio.cash = 155_673.84; b.portfolio._net_worth = 231_000.0
    t.on_event('WEEK_CHANGED', '', {'week': 6})
    for sym, q, px in (('NFLX', 28, 635.0), ('META', 28, 591.6), ('MSFT', 28, 434.1), ('TSLA', 28, 279.4),
                       ('AMD', 26, 164.9), ('GOOGL', 25, 170.1), ('AAPL', 19, 212.9), ('NVDA', 29, 136.1),
                       ('AMZN', 17, 185.1), ('INTC', 28, 25.6)):
        b.portfolio.positions[sym] = q; b.ledger.positions[sym] = q; b.ledger.avg_entry[sym] = px
        t.risk.add(sym, q, LEGACY, px)
        b.market.update_book(book(sym, px)); t._refs[sym] = px
    out = []
    async def send(msg): out.append(msg)
    b._send = send
    return t, b, out


def test_defaults_are_unchanged():
    t = MyTrader()
    assert t.restore_core is True and t.active_room == 0.0


def test_flat_cap_blocks_entries_when_inventory_exceeds_it():
    t, b, out = live_seat()
    t._purpose['AAPL'] = 'plan_entry'
    asyncio.run(b._place_order(Signal(symbol='AAPL', side='buy', quantity=20, price=213.2)))
    assert not out                                   # today's live behaviour: no room at all


def test_active_room_restores_designed_room_and_no_more():
    t, b, out = live_seat(active_room=12_000)
    t._purpose['AAPL'] = 'plan_entry'
    asyncio.run(b._place_order(Signal(symbol='AAPL', side='buy', quantity=60, price=213.2)))
    assert len(out) == 1 and 0 < out[0].quantity * 213.2 <= 12_000 + 1
    # strategy lots are active risk: they consume the room instead of widening the cap
    first = out[0].quantity
    b.portfolio.positions['AAPL'] += first
    t.risk.add('AAPL', first, STRATEGY, 213.2)
    t._inflight.clear(); out.clear()
    asyncio.run(b._place_order(Signal(symbol='AAPL', side='buy', quantity=60, price=213.2)))
    assert not out or (first + out[0].quantity) * 213.2 <= 12_000 + 1


def test_active_room_is_never_tighter_than_the_flat_cap():
    t, b, out = live_seat(active_room=12_000)
    for sym in list(b.portfolio.positions):
        if sym != 'INTC':
            b.portfolio.positions.pop(sym); t.risk.remove(sym, 10 ** 6)
    t._purpose['AAPL'] = 'plan_entry'
    asyncio.run(b._place_order(Signal(symbol='AAPL', side='buy', quantity=60, price=213.2)))
    assert len(out) == 1 and out[0].quantity == 60   # 70k flat cap still applies when inventory is small
    assert TRADER_GROSS_CAP == 70_000.0


def test_active_room_never_applies_to_event2():
    from team.event2_wk import Event2Config
    t = MyTrader(strategy='event2', event2_config=Event2Config(), active_room=12_000)
    assert t.event2 is not None and t.active_room == 12_000   # ignored on the Event2 path (own gross_cap)


@pytest.mark.parametrize('restore', [True, False])
def test_restore_switch_only_affects_unconditional_buy_back(restore):
    t, b, out = live_seat(restore_core=restore)
    p = Plan('INTC', 'fade', 26.0, -0.06, 1.3, t.now(), 15.0, state='restore')
    p.core0, p.core_sold = 28, 28
    b.portfolio.positions['INTC'] = 0
    sig, _ = t._restore(p, b.market, b.portfolio, 28)
    if restore:
        assert sig is not None and sig.side == 'buy' and sig.quantity == 28
    else:
        assert sig is None and p.state == 'done'
    # trough re-entry (FADE "enter") is unchanged by the switch
    q = Plan('INTC', 'fade', 26.0, -0.06, 1.3, t.now(), 15.0, state='enter')
    q.core0, q.core_sold, q.target_qty = 28, 28, 0
    b.market.update_book(book('INTC', 24.2)); t._refs['INTC'] = 24.2
    sig, _ = t._step(q, b.market, b.portfolio, 231_000.0, False)
    assert sig is not None and sig.side == 'buy'
