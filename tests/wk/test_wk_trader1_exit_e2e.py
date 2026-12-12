"""End-to-end execution audit of Trader 1 protective exits (inventory stop).

Unit-pipeline tests drive the production path exactly as `trading_loop` does:
strategy.generate_signal -> SDK risk.check_order -> _Bot._place_order -> wire, then feed the
venue's replies (OrderAck, TradeExecution, ORDER_NOT_FOUND, ErrorMsg, Leaderboard) through the
unchanged `_Bot.listen`. Replay tests run the real ExchangeServer in a subprocess
(research/nflx_replay.py), including the historical NFLX failure.
"""
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import trader.config as _config
from shared.messages import ErrorMsg, Leaderboard, OrderAck, TradeExecution
from tests.wk.test_wk_trader1_integration import make, book
from team.inventory_risk_wk import ENDOWMENT, RESTORED

ROOT = Path(__file__).resolve().parents[1]
ME = lambda: _config.TEAM_ID


class FakeWS:
    """Venue side of the socket: frames we queue are what `_Bot.listen` receives."""
    def __init__(self):
        self.frames, self.sent, self.closed = [], [], False
    def push(self, msg):
        self.frames.append(msg.model_dump_json())
    def __aiter__(self):
        return self
    async def __anext__(self):
        if not self.frames:
            raise StopAsyncIteration
        return self.frames.pop(0)
    async def close(self):
        self.closed = True



NOT_PORTED = ("needs research/nflx_replay.py + research/harness.py from the Trader 1 research line (and through them a second broker, research/strategies.py, alpha_lab/), not ported to develop; passes unchanged at ee28a88: docs/wk/TRADER1_TESTS_wk.md")

def seat(week=6, qty=28, entry=836.36, ref=635.0):
    t, b = make()
    t.on_event('WEEK_CHANGED', '', {'week': week})
    b.portfolio.positions['NFLX'] = qty
    b.ledger.positions['NFLX'] = qty
    b.ledger.avg_entry['NFLX'] = entry
    b.ledger.cash = b.portfolio.cash
    t.risk.add('NFLX', qty, RESTORED, entry)            # persisted provenance: restored core
    b.market.update_book(book('NFLX', ref)); t._refs['NFLX'] = ref
    b._ws = FakeWS()
    out = []
    async def send(msg): out.append(msg)
    b._send = send
    return t, b, out


def loop_once(b):
    """One iteration of the SDK trading_loop (engine/trader/trader.py)."""
    sig = b.strategy.generate_signal(b.market, b.portfolio)
    if sig is None:
        return None
    ok, _ = b.risk.check_order(sig.symbol, sig.side, sig.quantity, sig.price, b.portfolio, b.market)
    if ok:
        asyncio.run(b._place_order(sig))
    return sig


def orders(out):
    return [m for m in out if m.type == 'place_order']


def venue_reply(b, order, oid, fills=(), terminal=True):
    """ACK -> fills -> ORDER_NOT_FOUND for the bot's post-ACK cancel (venue order)."""
    b._ws.push(OrderAck(order_id=oid, team_id=ME(), symbol=order.symbol, side=order.side,
                        price=order.price, quantity=order.quantity))
    for i, (q, px) in enumerate(fills):
        b._ws.push(TradeExecution(trade_id=f'{oid}-{i}', symbol=order.symbol, price=px, quantity=q,
                                  buyer_id='mm', seller_id=ME(), aggressor='sell',
                                  fee=round(q * px * 0.004, 4), taker_id=ME(), maker_id='mm'))
    if terminal:
        b._ws.push(ErrorMsg(code='ORDER_NOT_FOUND', message=f'Order {oid!r} not found or not owned by {ME()}'))
    asyncio.run(b.listen())


def board(b, positions, avg_cost, tick):
    row = dict(team_id=ME(), cash=b.ledger.cash, positions=positions, avg_cost=avg_cost,
               realized_pnl=b.ledger.realized_pnl, total_fees_paid=b.ledger.fees, net_worth=200_000.0)
    b._ws.push(Leaderboard(traders=[row], brokers=[], exchange_fees=0.0, tick=tick))
    asyncio.run(b.listen())


# 1. entry-only constraints never block a protective sell ----------------------------------

def test_exit_ignores_cash_reserve_gross_cap_equity_floor_and_inactive_week():
    t, b, out = seat(week=0)
    b.portfolio.cash = 0.0                                  # below the 60% cash reserve
    b.portfolio.positions['META'] = 150; t._refs['META'] = 600.0   # gross far above $70k
    b.portfolio._net_worth = 50_000.0                       # below TRADER_EQUITY_HALT
    loop_once(b)
    (o,) = orders(out)
    assert (o.side, o.symbol, o.quantity, o.order_type) == ('sell', 'NFLX', 28, 'ioc')
    # The same constraints still block an ordinary sell in an inactive week and any buy.
    t._inflight.clear(); out.clear()
    from arena import Signal
    asyncio.run(b._place_order(Signal(symbol='META', side='sell', quantity=1, price=599.0)))
    asyncio.run(b._place_order(Signal(symbol='META', side='buy', quantity=1, price=601.0)))
    assert not orders(out)


# 2. priority over entries and nonessential resumption -------------------------------------

def test_exit_outranks_alpha_entry_reaction_and_resume_probe():
    t, b, out = seat()
    b.market.update_book(book('AAPL', 200.0)); t._refs['AAPL'] = 200.0; t._mids['AAPL'] = 200.0
    t.on_event('CALENDAR_EVENT', '', {'pct': 0.06, 'affected': ['AAPL'], 'ramp_ticks': 15,
                                      'overshoot': 1.3, 'tick': 1})    # RIDE entry wants a buy
    t._resume_pending.add('AAPL'); t._unanswered = [(0, {'AAPL'})]; t._venue_tick = 100
    loop_once(b)
    assert [(o.symbol, o.side) for o in orders(out)] == [('NFLX', 'sell')]


# 3/4/5/7. full pipeline: ACK -> partial fill -> terminal -> retry -> flat -> reconcile ----

def test_partial_fill_terminal_release_retry_and_reconciliation(caplog):
    caplog.set_level(logging.WARNING)
    t, b, out = seat()
    loop_once(b)
    o1 = orders(out)[-1]
    for _ in range(5):                                      # repeated ticks while in flight
        loop_once(b)
    assert len(orders(out)) == 1                            # no duplicate order
    venue_reply(b, o1, 'oid-1', fills=[(10, 634.0)])
    assert not t._inflight and b.portfolio.positions['NFLX'] == 18 and b.ledger.positions['NFLX'] == 18
    assert any(m.type == 'cancel_order' and m.order_id == 'oid-1' for m in out)
    loop_once(b)
    o2 = orders(out)[-1]
    assert (o2.side, o2.quantity) == ('sell', 18)           # authoritative remainder, not 28
    venue_reply(b, o2, 'oid-2', fills=[(18, 633.5)])
    assert 'NFLX' not in b.portfolio.positions or b.portfolio.positions['NFLX'] == 0
    assert loop_once(b) is None
    assert 'RISK STOP EXIT COMPLETE NFLX' in caplog.text and 'NFLX' not in t.risk.exits
    board(b, {}, {}, tick=10)
    assert b.ledger.reconcile(**b._row_state(b._last_row)) == []
    assert all(o.side == 'sell' for o in orders(out)) and sum(o.quantity for o in orders(out)) == 46
    # fees = actual execution notional x 40 bps taker, booked by ledger exactly as charged
    assert b.ledger.fees == pytest.approx(10 * 634.0 * .004 + 18 * 633.5 * .004, abs=1e-6)


def test_quantity_clamped_to_position_and_never_flips_short():
    t, b, out = seat()
    t._shorts_allowed = True                                # shorts legal this week
    sig = b.strategy.generate_signal(b.market, b.portfolio)
    b.portfolio.positions['NFLX'] = 9                       # fills landed after the signal
    asyncio.run(b._place_order(sig))
    assert orders(out)[-1].quantity == 9


def test_inflight_entry_delays_exit_only_until_terminal_confirmation(caplog):
    caplog.set_level(logging.WARNING)
    t, b, out = seat()
    t._inflight['AAPL'] = ['buy', 5, t.now(), 200.0]; b._terminal_orders['oid-a'] = 'AAPL'
    assert loop_once(b) is None and 'waiting for terminal confirmation of AAPL' in caplog.text
    b._ws.push(ErrorMsg(code='ORDER_NOT_FOUND', message=f"Order 'oid-a' not found or not owned by {ME()}"))
    asyncio.run(b.listen())
    loop_once(b)
    assert orders(out)[-1].symbol == 'NFLX'


def test_stalled_inflight_fails_closed_to_reconnect_and_exit_resumes(caplog):
    caplog.set_level(logging.WARNING)
    t, b, out = seat()
    t._inflight['NFLX'] = ['sell', 28, t.now() - 60, 634.0]   # confirmation never arrived
    asyncio.run(b._check_stalled())
    assert b._ws.closed and 'RISK ORDER STALLED' in caplog.text
    assert t._inflight                                       # not released by wall clock
    t.on_reconnect(); b._resync = True; b._ws = FakeWS()
    assert loop_once(b) is None                              # waits for authoritative snapshot
    board(b, {'NFLX': 28}, {'NFLX': 836.36}, tick=20)
    loop_once(b)
    assert (orders(out)[-1].symbol, orders(out)[-1].quantity) == ('NFLX', 28)


def test_rejected_exit_logged_as_unprotected_and_retried_only_after_resync(caplog):
    caplog.set_level(logging.WARNING)
    t, b, out = seat()
    loop_once(b)
    b._ws.push(ErrorMsg(code='SYMBOL_HALTED', message='NFLX is halted'))
    asyncio.run(b.listen())
    assert 'RISK STOP EXIT REJECTED NFLX [SYMBOL_HALTED] NFLX is halted' in caplog.text
    assert 'NOT protected' in caplog.text and b._ws.closed and 'NFLX' in t.risk.exits
    t.on_reconnect(); b._resync = True; b._has_server_snapshot = False; b._ws = FakeWS()
    n = len(orders(out))
    assert loop_once(b) is None and len(orders(out)) == n    # no blind retry
    board(b, {'NFLX': 28}, {'NFLX': 836.36}, tick=30)
    loop_once(b)
    assert len(orders(out)) == n + 1 and orders(out)[-1].quantity == 28


def test_velocity_halt_mid_exit_preserves_remainder(caplog):
    caplog.set_level(logging.WARNING)
    t, b, out = seat()
    loop_once(b)
    venue_reply(b, orders(out)[-1], 'oid-h', fills=[(8, 634.0)])
    t.on_event('TRADING_HALT', '', {'symbol': 'NFLX'})
    assert loop_once(b) is None and 'symbol halted' in caplog.text
    t.on_event('TRADING_RESUMED', '', {'symbol': 'NFLX'})
    loop_once(b)
    assert (orders(out)[-1].side, orders(out)[-1].quantity) == ('sell', 20) and 'NFLX' in t._resume_sent


def test_stale_snapshot_and_week_transition_preserve_pending_exit(caplog):
    caplog.set_level(logging.WARNING)
    t, b, out = seat(week=6)
    b._snapshot_at = time.monotonic() - 60
    loop_once(b)
    assert not orders(out) and 'stale snapshot' in caplog.text and 'NFLX' in t.risk.exits
    t.on_event('WEEK_CHANGED', '', {'week': 0})              # plans cleared; exit must survive
    assert 'NFLX' in t.risk.exits
    b._snapshot_at = time.monotonic()
    loop_once(b)
    assert (orders(out)[-1].side, orders(out)[-1].quantity) == ('sell', 28)


def test_grant_onto_pending_exit_exits_only_the_triggered_lots():
    t, b, out = seat()
    loop_once(b)
    venue_reply(b, orders(out)[-1], 'oid-g', fills=[(20, 634.0)])        # 8 left
    b._between_sessions = True
    b.portfolio.positions['NFLX'] = 12; b.ledger.positions['NFLX'] = 12  # +4 starting grant
    loop_once(b)
    assert orders(out)[-1].quantity == 8                                 # restored remainder only
    assert t.risk.qty('NFLX', (ENDOWMENT,)) == 4                          # endowment has its own policy


# Replays through the real ExchangeServer (subprocess: exchange config is process-global) ---

HIST = [Path(os.environ['TRADER1_LOG_DIR']) if os.environ.get('TRADER1_LOG_DIR') else ROOT / 'logs',
        Path('/Users/castorzhao/Desktop/FINM_33500/2026Autumn-6-fresh/logs')]


def replay(case, variant, tmp_path, population='thin'):
    out = tmp_path / f'{case}_{variant}.json'
    cp = subprocess.run([sys.executable, '-m', 'research.nflx_replay', 'one', '--case', case,
                         '--variant', variant, '--population', population, '--out', str(out)],
                        cwd=ROOT, capture_output=True, text=True, timeout=600)
    assert cp.returncode == 0, cp.stderr[-2000:]
    return json.loads(out.read_text())


def assert_exit_executed(r):
    trig = [i for i, l in enumerate(r['log']) if l[2].startswith('RISK INVENTORY STOP NFLX')]
    assert trig, 'stop never triggered'
    after = r['log'][trig[0]:]
    sent = [l for l in after if l[2].startswith('Order sent') and ' NFLX ' in l[2]]
    assert sent and all(l[2].startswith('Order sent: sell') for l in sent)       # exits only
    assert any('RISK STOP EXIT COMPLETE NFLX' in l[2] for l in after)
    assert r['at_week5_close']['positions'].get('NFLX', 0) == 0 or r['case'] == 'synthetic_orphan150'
    assert r['accounting_errors'] == [] and set(r['wire_errors']) <= {'ORDER_NOT_FOUND'}
    assert r['never_short'] if 'never_short' in r else all(q >= 0 for q in r['final']['positions'].values())
    assert not any('REJECT' in l[2] for l in r['log'])


@pytest.mark.skip(reason=NOT_PORTED)
@pytest.mark.parametrize('population', ['thin', 'mixed'])
def test_replay_synthetic_nflx_failure_prevented(tmp_path, population):
    ctl = replay('synthetic_nflx', 'control', tmp_path, population)
    assert ctl['at_week5_close']['positions']['NFLX'] == 24 and ctl['final']['positions']['NFLX'] == 28
    fix = replay('synthetic_nflx', 'fix', tmp_path, population)
    assert_exit_executed(fix)


@pytest.mark.skip(reason=NOT_PORTED)
def test_replay_week0_orphan_exit_with_partial_fills(tmp_path):
    ctl = replay('synthetic_orphan150', 'control', tmp_path)
    assert ctl['final']['positions']['NFLX'] == 154
    fix = replay('synthetic_orphan150', 'fix', tmp_path)
    assert_exit_executed(fix)
    assert fix['final']['week'] == 0 and fix['final']['positions'].get('NFLX', 0) == 4   # grant kept
    sells = [f for f in fix['fills'] if f['symbol'] == 'NFLX' and f['side'] == 'sell']
    assert sum(f['qty'] for f in sells) == 150 and len(sells) > 1             # partials retried
    assert sum(f['fee'] for f in sells) == pytest.approx(sum(f['qty'] * f['price'] for f in sells) * .003, rel=1e-6)



@pytest.mark.skip(reason=NOT_PORTED)
@pytest.mark.skipif(not any((d / '6_rings_trader_1_20261029_165753.log').exists() for d in HIST),
                    reason='historical seat log not on this machine (gitignored private data)')
def test_replay_historical_nflx_oct29_failure_prevented(tmp_path):
    ctl = replay('oct29_resume', 'control', tmp_path)
    assert ctl['at_week5_close']['positions']['NFLX'] == 24
    assert ctl['at_week5_close']['avg_cost']['NFLX'] == pytest.approx(836.36, abs=.01)
    assert ctl['final']['positions']['NFLX'] == 28                           # the observed live state
    fix = replay('oct29_resume', 'fix', tmp_path)
    assert_exit_executed(fix)
    trig = next(l for l in fix['log'] if l[2].startswith('RISK INVENTORY STOP NFLX'))
    assert trig[1] == '17:36:25' and 'RESTORED qty=24 anchor=837.71' in trig[2]
    assert fix['at_week5_close']['positions'].get('NFLX', 0) == 0


@pytest.mark.skip(reason=NOT_PORTED)
def test_replay_restart_mid_exit_after_recovery_resumes_from_saved_state(tmp_path):
    fix = replay('synthetic_restart', 'fix', tmp_path)
    assert_exit_executed(fix)
    lines = [l[2] for l in fix['log']]
    i = lines.index('PROCESS RESTART (replay)')
    assert any(x.startswith('FILL sell') for x in lines[:i]) and any(x.startswith('FILL sell') for x in lines[i:])
    after = [p for p in fix['nflx_path'] if p['tick'] >= 15]
    assert after and all(p['nflx_ref'] > 823.81 for p in after)       # recovered above the trigger
    assert fix['at_week5_close']['positions'].get('NFLX', 0) == 0


@pytest.mark.skip(reason=NOT_PORTED)
@pytest.mark.skipif(not any((d / '6_rings_trader_1_20261102_103800.log').exists() for d in HIST),
                    reason='historical seat log not on this machine (gitignored private data)')
def test_replay_nov02_restart_does_not_liquidate_on_historical_basis(tmp_path):
    fix = replay('nov02_restart', 'fix', tmp_path)
    assert not fix['fills'] and fix['final']['positions']['NFLX'] == 28
    assert not any('RISK INVENTORY STOP' in l[2] for l in fix['log'])
