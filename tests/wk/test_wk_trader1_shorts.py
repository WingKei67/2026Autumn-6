"""Event shorts + legacy overshoot trim (default off = C3): gating, limits, covers, accounting."""
import asyncio
import time

import pytest

from arena import Signal
from team.inventory_risk_wk import LEGACY, STRATEGY
from team.trader_wk import MyTrader, _Bot, SEAT_POSITION_CAP
from tests.wk.test_wk_trader1_integration import book


def seat(shorts=True, trim=False, week=6, shorts_allowed=True):
    t = MyTrader(active_room=12_000, restore_core=False, event_shorts=shorts, legacy_trim=trim)
    b = _Bot(t)
    b._has_server_snapshot = True; b._snapshot_at = time.monotonic(); b._session_open = True
    b.portfolio.cash = 155_673.84; b.portfolio._net_worth = 231_000.0
    t._short_gate_known = True
    t.on_event('WEEK_CHANGED', '', {'week': week, 'flags': {'shorts_allowed': shorts_allowed}})
    t.taker = 0.004
    for sym, q, px in (('NFLX', 28, 600.0), ('AAPL', 19, 220.0)):
        b.portfolio.positions[sym] = q; b.ledger.positions[sym] = q; b.ledger.avg_entry[sym] = px
        t.risk.add(sym, q, LEGACY, px)
        b.market.update_book(book(sym, px)); t._refs[sym] = px; t._mids[sym] = px
    out = []
    async def send(msg): out.append(msg)
    b._send = send
    return t, b, out


def event(t, sym, pct, ov=1.3):
    t.on_event('CALENDAR_EVENT', '', {'pct': pct, 'affected': [sym], 'ramp_ticks': 15, 'overshoot': ov,
                                      'kind': 'earnings', 'tick': 1})


def test_default_off_is_c3():
    t = MyTrader()
    assert not t.event_shorts and not t.legacy_trim
    t._mids['NFLX'] = 600.0
    event(t, 'NFLX', -0.06)
    assert not t.shorts and not t.trims


@pytest.mark.parametrize('pct,planned', [(-0.06, False), (-0.03, True), (-0.025, True), (-0.012, False), (0.06, False)])
def test_short_plan_only_for_negative_news_with_edge_after_costs(pct, planned):
    t, b, _ = seat()
    event(t, 'NFLX', pct)
    assert ('NFLX' in t.shorts) is planned


def test_no_short_while_inventory_remains_then_short_within_limits():
    t, b, out = seat()
    event(t, 'NFLX', -0.03)
    sig, purpose = t._extension_entry(b.market, b.portfolio)
    assert sig is None                                        # 28 shares of inventory: derisk sells them first
    b.portfolio.positions['NFLX'] = 0; t.risk.remove('NFLX', 28)
    b.market.update_book(book('NFLX', 595.0)); t._refs['NFLX'] = 595.0
    sig, purpose = t._extension_entry(b.market, b.portfolio)
    assert purpose == 'short_entry' and sig.side == 'sell' and sig.price == pytest.approx(600 * (1 - .015), abs=.01)
    t._purpose['NFLX'] = purpose
    asyncio.run(b._place_order(sig))
    assert len(out) == 1 and out[0].side == 'sell' and 0 < out[0].quantity <= min(SEAT_POSITION_CAP, sig.quantity)
    assert out[0].quantity * 595 <= 12_000 + 600                # within the active room


@pytest.mark.parametrize('block', ['locked', 'ssr', 'exited'])
def test_short_entry_gates(block):
    t, b, out = seat(shorts_allowed=(block != 'locked'))
    event(t, 'NFLX', -0.03)
    b.portfolio.positions['NFLX'] = 0; t.risk.remove('NFLX', 28)
    if block == 'ssr': t._ssr.add('NFLX')
    if block == 'exited': t.risk.exited_at['NFLX'] = t.now()
    t._purpose['NFLX'] = 'short_entry'
    asyncio.run(b._place_order(Signal(symbol='NFLX', side='sell', quantity=10, price=590.0)))
    assert not out


def test_orphan_short_is_covered_even_in_an_inactive_week_and_creates_no_lot():
    t, b, out = seat()
    b.portfolio.positions['NFLX'] = -12
    t.on_event('WEEK_CHANGED', '', {'week': 0})               # inactive week, plans cleared
    sig = t.on_tick(b.market, b.portfolio)
    assert sig.side == 'buy' and sig.quantity == 12 and t._purpose['NFLX'] == 'short_cover'
    asyncio.run(b._place_order(sig))
    assert len(out) == 1 and out[0].quantity == 12
    lots_before = t.risk.qty('NFLX')
    t._order_purpose['NFLX'] = 'short_cover'
    t.on_fill('buy', 'NFLX', 12, 601.0)
    assert t.risk.qty('NFLX') == lots_before                  # covering a short is not inventory


def test_cover_reasons_trough_and_squeeze():
    t, b, _ = seat()
    event(t, 'NFLX', -0.03)
    sp = t.shorts['NFLX']; sp['held'], sp['entry_px'] = 10, 591.0
    b.portfolio.positions['NFLX'] = -10
    b.market.update_book(book('NFLX', 600 * (1 - 1.3 * .03))); t._refs['NFLX'] = 576.6
    assert t._short_cover(b.market, b.portfolio).quantity == 10   # trough target
    b.market.update_book(book('NFLX', 591 * 1.02)); t._refs['NFLX'] = 602.8
    assert t._short_cover(b.market, b.portfolio) is not None      # squeeze stop


def test_legacy_trim_sells_only_initial_inventory_into_the_overshoot():
    t, b, _ = seat(shorts=False, trim=True)
    event(t, 'AAPL', 0.03)
    assert 'AAPL' not in t.trims                              # below the trim edge threshold
    event(t, 'AAPL', 0.07)
    assert 'AAPL' in t.trims
    t.risk.add('AAPL', 5, STRATEGY, 225.0); b.portfolio.positions['AAPL'] = 24
    b.market.update_book(book('AAPL', 220 * (1 + .9 * 1.3 * .07) + 0.5)); t._refs['AAPL'] = 238.5
    sig, purpose = t._extension_entry(b.market, b.portfolio)
    assert purpose == 'legacy_trim' and sig.quantity == 19     # LEGACY only, not the strategy lot


def test_cover_waits_for_a_real_ask_instead_of_spamming_iocs():
    from shared.messages import BookSnapshot
    t, b, _ = seat()
    b.portfolio.positions['NFLX'] = -10
    b.market.update_book(BookSnapshot(symbol='NFLX', bids=[[599.0, 5]], asks=[], mid_price=599.0, spread=0.0,
                                      ref_price=600.0))
    assert t._short_cover(b.market, b.portfolio) is None      # one-sided book: wait, never fire blind IOCs
    b.market.update_book(book('NFLX', 600.0))
    assert t._short_cover(b.market, b.portfolio).quantity == 10


def test_no_short_on_moves_that_trigger_the_velocity_halt():
    t, b, _ = seat()
    event(t, 'NFLX', -0.04)                                   # scripted 1.3 x 4 % = 5.2 % >= halt threshold
    assert 'NFLX' not in t.shorts
    t._halted_symbols.add('AAPL'); event(t, 'AAPL', -0.03)
    assert 'AAPL' not in t.shorts
