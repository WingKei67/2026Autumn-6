"""Round II execution extension (TRADER_EXECUTION): default IOC unchanged; maker orders bounded, pre-emptible,
terminal-confirmed by cancel-twice; protective exits, derisk and stops always IOC."""
import asyncio
import time

import pytest

from arena import Signal
from shared.messages import ErrorMsg, OrderAck
from team.inventory_risk_wk import LEGACY, RESTORED
from team.trader_wk import MyTrader, _Bot, MAKER_WAIT_S
from week2.week02_alpha_bot import Plan
from tests.wk.test_wk_trader1_integration import book


def seat(execution='maker_adaptive', **kw):
    t = MyTrader(execution=execution, active_room=12_000, restore_core=False, **kw)
    b = _Bot(t)
    b._has_server_snapshot = True; b._snapshot_at = time.monotonic(); b._session_open = True
    b.portfolio.cash = 155_673.84; b.portfolio._net_worth = 231_000.0
    t.on_event('WEEK_CHANGED', '', {'week': 6})
    for sym, q, px in (('AAPL', 19, 215.0), ('NFLX', 28, 720.0)):
        b.portfolio.positions[sym] = q; b.ledger.positions[sym] = q; b.ledger.avg_entry[sym] = px
        t.risk.add(sym, q, LEGACY, px)
        b.market.update_book(book(sym, px)); t._refs[sym] = px
    t._last_mkt = b.market
    out = []
    async def send(msg): out.append(msg)
    b._send = send
    return t, b, out


def fade(t, sym='AAPL', state='enter', pct=-0.03):
    p = Plan(sym, 'fade', 220.0, pct, 1.3, t.now(), 15.0, state=state)
    p.core0, p.core_sold = 19, 19
    t.plans[sym] = p
    return p


def ride(t, sym='AAPL', pct=0.03, state='enter'):
    p = Plan(sym, 'ride', 210.0, pct, 1.3, t.now(), 15.0, state=state)
    t.plans[sym] = p
    return p


def cls(t, sym, side, purpose):
    t._purpose[sym] = purpose
    return t._exec_class(Signal(symbol=sym, side=side, quantity=1, price=215.0))


def test_default_execution_is_ioc_everywhere():
    t = MyTrader()
    assert t.execution == 'ioc'
    fade(t)
    assert cls(t, 'AAPL', 'buy', 'plan_entry') == 'taker'


@pytest.mark.parametrize('mode,ride_low,ride_high,target_exit', [
    ('maker_entry', 'maker', 'maker', 'taker'),
    ('maker_adaptive', 'taker', 'taker', 'maker'),
    ('maker_hybrid', 'maker', 'taker', 'maker')])
def test_classification(mode, ride_low, ride_high, target_exit):
    t, b, _ = seat(mode)
    fade(t)
    assert cls(t, 'AAPL', 'buy', 'plan_entry') == 'maker'          # FADE trough entry
    assert cls(t, 'AAPL', 'sell', 'derisk') == 'taker'
    assert cls(t, 'AAPL', 'buy', 'react') == 'taker'
    ride(t, pct=0.03); assert cls(t, 'AAPL', 'buy', 'plan_entry') == ride_low
    ride(t, pct=0.06); assert cls(t, 'AAPL', 'buy', 'plan_entry') == ride_high
    p = ride(t, pct=0.03, state='hold'); p.entry_px = 200.0         # mid 215 >= take 217? no -> time exit
    assert cls(t, 'AAPL', 'sell', 'plan_exit') == target_exit
    p.entry_px = 230.0                                              # mid below the stop -> always IOC
    assert cls(t, 'AAPL', 'sell', 'plan_exit') == 'taker'
    t.risk.add('NFLX', 1, RESTORED, 900.0); t.risk.evaluate({'NFLX': 720.0})
    fade(t, 'NFLX')
    assert cls(t, 'NFLX', 'buy', 'plan_entry') == 'taker'           # symbol with a protective exit


def place(t, b, sig, purpose='plan_entry'):
    t._purpose[sig.symbol] = purpose
    asyncio.run(b._place_order(sig))



def test_maker_order_rests_at_touch_and_ends_by_cancel_twice(monkeypatch):
    t, b, out = seat()
    fade(t)
    place(t, b, Signal(symbol='AAPL', side='buy', quantity=19, price=220.0))
    o = out[-1]
    assert o.order_type == 'limit' and o.price == pytest.approx(214.96)   # bid 214.95 + 1c, never crosses 215.05
    assert 'AAPL' in t._maker and 'AAPL' in t._inflight
    feed(b, [OrderAck(order_id='o-1', team_id=o.team_id, symbol='AAPL', side='buy', price=o.price, quantity=19)])
    assert len(out) == 1                                   # no post-ACK cancel for a resting maker order
    t.now = lambda: time.time() + MAKER_WAIT_S + 1         # deadline passes
    feed(b, [book('AAPL', 215.0)])
    cancels = [m for m in out if m.type == 'cancel_order']
    assert len(cancels) == 2 and {c.order_id for c in cancels} == {'o-1'}
    nf = ErrorMsg(code='ORDER_NOT_FOUND', message="Order 'o-1' not found or not owned by x")
    feed(b, [nf])
    assert 'AAPL' not in t._inflight and 'AAPL' not in t._maker and not b._ws_closed
    feed(b, [nf])                                          # second reply is swallowed, never a reconnect
    assert not b._ws_closed
    t._purpose['AAPL'] = 'plan_entry'
    assert t._exec_class(Signal(symbol='AAPL', side='buy', quantity=1, price=220.0)) == 'taker'   # fallback


def test_protective_exit_preempts_a_resting_maker_order():
    t, b, out = seat()
    fade(t)
    place(t, b, Signal(symbol='AAPL', side='buy', quantity=19, price=220.0))
    o = out[-1]
    feed(b, [OrderAck(order_id='o-2', team_id=o.team_id, symbol='AAPL', side='buy', price=o.price, quantity=19)])
    t.risk.add('NFLX', 5, RESTORED, 800.0)                 # NFLX at 720: -10 % -> exit triggers
    assert t.on_tick(b.market, b.portfolio) is None        # slot still held this tick
    assert t._maker['AAPL']['cancel'] is True
    feed(b, [book('AAPL', 215.0)])
    assert sum(m.type == 'cancel_order' for m in out) == 2


def test_ioc_mode_keeps_single_post_ack_cancel():
    t, b, out = seat('ioc')
    fade(t)
    place(t, b, Signal(symbol='AAPL', side='buy', quantity=19, price=220.0))
    o = out[-1]
    assert o.order_type == 'ioc'
    feed(b, [OrderAck(order_id='o-3', team_id=o.team_id, symbol='AAPL', side='buy', price=o.price, quantity=19)])
    assert sum(m.type == 'cancel_order' for m in out) == 1


def test_conviction_room_scales_with_announced_move():
    t, b, out = seat('ioc', conviction_room=True)
    for pct, mult in ((0.01, .5), (0.03, 1.0), (0.05, 1.5), (0.07, 2.0)):
        ride(t, pct=pct)
        assert t._room_mult('AAPL') == mult
    assert MyTrader()._room_mult('AAPL') == 1.0


class _WS:
    def __init__(self, frames): self.frames = list(frames)
    def __aiter__(self): return self
    async def __anext__(self):
        if not self.frames:
            raise StopAsyncIteration
        return self.frames.pop(0)
    async def close(self): pass


def feed(b, msgs):
    """Run the production listen() loop over these frames."""
    b._ws_closed = getattr(b, '_ws_closed', False)
    ws = _WS([m.model_dump_json() for m in msgs])
    async def close():
        b._ws_closed = True
    ws.close = close
    b._ws = ws
    asyncio.run(b.listen())
