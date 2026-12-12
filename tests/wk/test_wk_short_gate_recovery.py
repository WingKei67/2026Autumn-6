"""Authoritative scenario permission, independently confirmed SSR state, no live routing."""
import asyncio
import pytest
from arena import Signal
from team.trader_wk import MyTrader
from tests.wk.test_wk_trader1_shorts import seat

FLAGS={'week':6,'flags':{'shorts_allowed':True}}
def market_state(week=6,ssr=(),halted=(),market_halted=False):
    return dict(week=week,ssr_active=list(ssr),halted_symbols=list(halted),market_halted=market_halted)
def late():
    t=MyTrader();t.on_event('WEEK_CHANGED','',FLAGS);t.on_reconnect()
    t.on_session_open(dict(week=6,late_join=True))
    return t

def test_fresh_session_open_preserves_authoritative_permission_if_flags_omitted():
    t=MyTrader();t.on_event('WEEK_CHANGED','',FLAGS)
    assert not t._shorts_allowed
    t.on_session_open({'week':6})
    assert t._shorts_allowed

def test_reconnect_requires_current_explicit_ssr_and_market_snapshot():
    t=late();assert not t._shorts_allowed
    t.on_event('MARKET_STATE','',market_state(ssr=['AAPL']))
    assert t._shorts_allowed and t._ssr=={'AAPL'}

@pytest.mark.parametrize('missing',['week','ssr_active','halted_symbols','market_halted'])
def test_incomplete_market_state_never_unblocks_reconnect(missing):
    t=late();d=market_state();d.pop(missing)
    t.on_event('MARKET_STATE','',d)
    assert not t._shorts_allowed

def test_stale_week_snapshot_never_unblocks_reconnect():
    t=late();t.on_event('MARKET_STATE','',market_state(5))
    assert not t._shorts_allowed

def test_explicit_venue_denial_survives_session_open_and_market_replay():
    t=late();t.on_event('WEEK_CHANGED','',{'week':6,'flags':{'shorts_allowed':False}})
    t.on_session_open({'week':6});t.on_event('MARKET_STATE','',market_state())
    assert not t._shorts_allowed

def test_permission_not_carried_into_another_week():
    t=late();t.on_event('WEEK_CHANGED','',{'week':7})
    t.on_session_open({'week':7});t.on_event('MARKET_STATE','',market_state(7))
    assert not t._shorts_allowed

@pytest.mark.parametrize('restriction',['ssr','symbol_halt','market_halt'])
def test_recovery_keeps_outbound_short_restrictions(restriction):
    t,b,out=seat();t.on_reconnect()
    b.portfolio.positions['NFLX']=0;t.risk.remove('NFLX',28)
    t.on_session_open({'week':6,'late_join':True})
    d=market_state(ssr=['NFLX'] if restriction=='ssr' else [],halted=['NFLX'] if restriction=='symbol_halt' else [],market_halted=restriction=='market_halt')
    from shared.messages import SessionEvent
    asyncio.run(b._on_session_event(SessionEvent(event='MARKET_STATE',message='Current trading gates',data=d)))
    assert t._shorts_allowed
    t._purpose['NFLX']='short_entry'
    asyncio.run(b._place_order(Signal(symbol='NFLX',side='sell',quantity=10,price=590.)))
    assert not out

def test_fresh_complete_snapshot_replaces_expired_ssr_not_union():
    t=late();t._ssr={'OLD'}
    t.on_event('MARKET_STATE','',market_state(ssr=['NEW']))
    assert t._ssr=={'NEW'}


def test_recovered_unrestricted_short_reaches_existing_outbound_path():
    t,b,out=seat();t.on_reconnect();b.portfolio.positions['NFLX']=0;t.risk.remove('NFLX',28)
    t.on_session_open({'week':6,'late_join':True})
    from shared.messages import SessionEvent
    asyncio.run(b._on_session_event(SessionEvent(event='MARKET_STATE',message='',data=market_state())))
    t._purpose['NFLX']='short_entry'
    asyncio.run(b._place_order(Signal(symbol='NFLX',side='sell',quantity=10,price=590.)))
    assert len(out)==1 and out[0].side=='sell' and out[0].quantity==10

@pytest.mark.parametrize('data',[{'week':6},market_state(5)])
def test_incomplete_or_stale_replay_cannot_lift_known_halts(data):
    t,b,out=seat();t.on_reconnect();t._market_halted=True;t._halted_symbols={'NFLX'}
    from shared.messages import SessionEvent
    asyncio.run(b._on_session_event(SessionEvent(event='MARKET_STATE',message='',data=data)))
    assert t._market_halted and 'NFLX' in t._halted_symbols and not t._shorts_allowed


def test_new_ssr_after_recovery_still_blocks_the_short():
    t,b,out=seat();t.on_reconnect();b.portfolio.positions['NFLX']=0;t.risk.remove('NFLX',28)
    t.on_event('MARKET_STATE','',market_state())
    t.on_event('SSR_ON','',{'symbol':'NFLX'})
    t._purpose['NFLX']='short_entry'
    asyncio.run(b._place_order(Signal(symbol='NFLX',side='sell',quantity=10,price=590.)))
    assert not out


@pytest.mark.parametrize('allowed',[False,True])
def test_market_state_honors_explicit_current_venue_permission(allowed):
    t=late();d=market_state();d['flags']={'shorts_allowed':allowed}
    t.on_event('MARKET_STATE','',d)
    assert t._shorts_allowed is allowed
