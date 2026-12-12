"""Cash-residual reconciliation under back-to-back orders, partial fills and reconnect.

Regression for the accelerated-stress $34 mismatch (research/A5_RECON_ROOT_CAUSE.md): idle-cash interest
was only absorbed on leaderboard rows with NO order in flight, so a burst of orders let it pile up past the
per-row bound, after which it was never absorbed again. A residual is now non-trade exactly when the row's
positions equal ours (every fill moves a position), and the bound is per venue tick elapsed.
"""
import time

import pytest
import trader.config as cfg
from shared.messages import Leaderboard, TradeExecution
from team.ledger_wk import Ledger
from team.trader_wk import MyTrader, _Bot

RATE = 2e-6                                     # engine CASH_INTEREST_PER_TICK


class Venue:
    """The exchange side of one seat: cash earns interest each tick; fills move cash and positions."""

    def __init__(self, cash):
        self.cash, self.positions, self.fees, self.tick, self.interest = cash, {}, 0.0, 0, 0.0

    def advance(self):
        self.tick += 1
        i = self.cash * RATE
        self.cash += i; self.interest += i

    def fill(self, side, sym, qty, px, fee):
        d = qty if side == 'buy' else -qty
        self.positions[sym] = self.positions.get(sym, 0) + d
        self.cash -= d * px + fee; self.fees += fee
        return TradeExecution(trade_id=f'x{self.tick}{sym}{qty}', symbol=sym, price=px, quantity=qty,
                              buyer_id=cfg.TEAM_ID if side == 'buy' else 'cp', seller_id='cp' if side == 'buy' else cfg.TEAM_ID,
                              aggressor=side, fee=fee, taker_id=cfg.TEAM_ID, tick=self.tick)

    def row(self):
        return Leaderboard(traders=[{'team_id': cfg.TEAM_ID, 'cash': round(self.cash, 2),
                                     'positions': {s: q for s, q in self.positions.items() if q},
                                     'avg_cost': {}, 'net_worth': self.cash, 'realized_pnl': 0.0,
                                     'unrealized_pnl': 0.0, 'total_fees_paid': round(self.fees, 2)}],
                           brokers=[], exchange_fees=0, tick=self.tick)


@pytest.fixture
def seat(tmp_path):
    bot = _Bot(MyTrader())
    bot.ledger = Ledger(cash=175_000.0)
    bot.portfolio.cash = 175_000.0; bot.portfolio.positions = {}
    bot._state_path = tmp_path / 'state.json'
    bot._has_server_snapshot = True; bot._snapshot_at = time.monotonic()
    return bot, Venue(175_000.0)


def step(bot, v, n=1):
    for _ in range(n):
        v.advance(); bot._on_leaderboard(v.row())


def test_interest_during_back_to_back_orders_and_partial_fills_is_absorbed(seat):
    bot, v = seat
    step(bot, v, 5)
    for k, sym in enumerate(['TSLA', 'AMZN', 'GOOGL', 'META', 'INTC'] * 4):    # 20 orders, never a row without one in flight
        bot._owner._inflight = {sym: ['buy', 60, time.time()]}
        step(bot, v, 3)
        px = 100.0 + k
        filled = 25 if k % 2 else 60                                          # every other IOC is a partial fill
        for q in ((filled,) if filled == 60 else (15, 10)):                  # a partial may arrive as several prints
            bot._on_trade(v.fill('buy', sym, q, px, round(q * px * .004, 4)))
            step(bot, v, 2)                                                  # rows while the IOC is still open
        step(bot, v, 4)
        nxt = ['TSLA', 'AMZN', 'GOOGL', 'META', 'INTC'][(k + 1) % 5]
        bot._owner._inflight = {nxt: ['buy', 60, time.time()]}               # next order sent before IOC COMPLETE row
    bot._owner._inflight = {}
    step(bot, v, 200)                                                        # cash now small: per-row bound is $5
    assert abs(bot.ledger.cash - v.cash) < 0.01
    assert bot.ledger.positions == v.positions
    assert bot.ledger.reconcile(cash=v.cash, positions=v.positions, realized_pnl=0.0, fees=v.fees) == []
    assert bot._inferred_cash_adjustments == pytest.approx(v.interest, abs=0.01)


def test_rows_while_a_fill_is_in_transit_are_not_absorbed_then_caught_up(seat):
    bot, v = seat
    bot._owner._inflight = {'AAPL': ['buy', 60, time.time()]}
    tx = v.fill('buy', 'AAPL', 60, 220.0, 52.8)                              # venue booked it; message not yet received
    before = bot.ledger.cash
    step(bot, v, 30)
    assert bot.ledger.cash == before                                          # positions differ: nothing inferred
    bot._on_trade(tx)
    step(bot, v)                                                             # 31 ticks of interest absorbed at once
    assert abs(bot.ledger.cash - v.cash) < 0.01
    assert bot._inferred_cash_adjustments == pytest.approx(v.interest, abs=0.01)


def test_unexplained_cash_is_never_absorbed(seat):
    bot, v = seat
    step(bot, v, 3)
    v.cash += 50.0                                                           # e.g. a missed non-position cash event
    step(bot, v)
    assert bot.ledger.reconcile(cash=v.cash, positions=v.positions, realized_pnl=0.0) != []
    v.positions['AAPL'] = 5                                                  # a fill we never received
    step(bot, v, 50)
    assert bot.ledger.positions != v.positions and abs(bot.ledger.cash - v.cash) > 49


def test_reconnect_resync_resets_the_tick_bound(seat):
    bot, v = seat
    step(bot, v, 3)
    bot._resync = True
    for _ in range(40):
        v.advance()                                                          # disconnected: rows not received
    bot._on_leaderboard(v.row())                                             # resync adopts the venue's books
    assert bot._accrual_tick == v.tick and abs(bot.ledger.cash - v.cash) < 0.01
    step(bot, v, 10)
    assert abs(bot.ledger.cash - v.cash) < 0.01
