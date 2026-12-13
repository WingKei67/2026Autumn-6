"""The finale bot, shipped (HW 9): team/trader_finale.py's strategy, unchanged,
with team/kill_switch.py's RiskGuard at the top of on_tick.

    on_tick(market, portfolio)
      1. guard.pre_tick   daily-loss stop: once tripped, flatten one position
                          per call, then None for the rest of the session.
                          A tick whose equity cannot be marked sends nothing.
      2. strategy         FinaleTrader.on_tick (week 10's decisions); if it
                          raises, the tick returns None and the bot lives on.
      3. guard.allow      cut the signal to max shares per symbol, max gross
                          notional, the cash, and drop a zero/NaN-priced one.

When the guard trips it also latches team/risk.py's kill switch with
flatten=True, so the finale bot's other order paths (tells, news, secondary
venues), which all ask the risk layer first, stop too. Live (persist_trip,
on by default when run as a program) it also writes the risk layer's kill
file, sessions/KILL_<team>, with "flatten" in it: a restarted process reads
it at its first risk tick and stays killed until a human deletes the file.
While the risk layer's switch is on (any reason), on_tick still runs the
strategy, so its clocks and averages stay current, but returns None.

Run:  make trader TRADER_MODULE=team.trader_shipped BOT=6_rings_trader_3
      Limits: GUARD_MAX_POS_SHARES, GUARD_MAX_GROSS_USD, GUARD_MAX_DAILY_LOSS_USD, ...
      Feature flag: SHIP_SPREAD_GATE_BPS=<bp> drops risk added into a wider spread (OFF = 0, default)
"""

from __future__ import annotations

import logging
import os

from team.kill_switch import GuardLimits, RiskGuard, finite_pos
from team.risk import RiskLimits
from team.trader_finale import FinaleTrader
from team.trader_finale import _run as _finale_run

logger = logging.getLogger("team.trader_shipped")


def spread_bps(bid: float, ask: float) -> float:
    """Quoted spread in basis points of the mid."""
    return 1e4 * (ask - bid) / ((ask + bid) / 2)


def _gate_from_env() -> float:
    """SHIP_SPREAD_GATE_BPS: 0 / unset = OFF (the default)."""
    return max(0.0, float(os.environ.get("SHIP_SPREAD_GATE_BPS", "0") or 0))


class ShippedTrader(FinaleTrader):
    """FinaleTrader behind a RiskGuard."""

    def __init__(self, limits: RiskLimits | None = None, guard: RiskGuard | None = None,
                 guard_limits: GuardLimits | None = None, persist_trip: bool = False,
                 spread_gate_bps: float | None = None) -> None:
        super().__init__(limits)
        self.guard = guard or RiskGuard(guard_limits or GuardLimits.from_env())
        if self.guard.on_trip is None:
            self.guard.on_trip = self._on_guard_trip
        self.persist_trip = persist_trip              # offline runs must never write the live kill file
        self.strategy_errors = 0
        # feature flag (OFF by default): no new risk into a spread wider than this
        self.spread_gate_bps = _gate_from_env() if spread_gate_bps is None else max(0.0, spread_gate_bps)
        self.spread_gated = 0

    def _on_guard_trip(self, reason: str) -> None:
        # every other live order path checks team/risk.py's switch: latch it too
        self.risk.kill(f"guard: {reason}", flatten=True, source="guard")
        path = self.risk.kill_file
        if self.persist_trip and path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"flatten\nguard: {reason}\ndelete this file to trade again\n")
                logger.error("GUARD: kill file %s written — a restart stays stopped", path)
            except OSError:
                logger.exception("GUARD: could not write the kill file %s", path)

    def _spread_gate(self, sig, market, portfolio):
        """Flag ON: drop a signal that adds risk into a spread wider than the gate.
        Flag OFF (0): return the signal untouched."""
        if self.spread_gate_bps <= 0 or sig is None:
            return sig
        pos = (getattr(portfolio, "positions", None) or {}).get(sig.symbol, 0)
        if pos and (sig.side == "sell") == (pos > 0):
            return sig                                       # reduces a position: always goes
        bid, ask = market.best_bid(sig.symbol), market.best_ask(sig.symbol)
        if not (finite_pos(bid) and finite_pos(ask)):
            return sig                                       # no quote: the guard decides
        if spread_bps(bid, ask) > self.spread_gate_bps:
            self.spread_gated += 1
            return None
        return sig

    def strategy(self, market, portfolio):
        """The finale's decision for this tick (overridable in tests)."""
        return super().on_tick(market, portfolio)

    def on_tick(self, market, portfolio):
        go, sig = self.guard.pre_tick(market, portfolio)     # FIRST: before any signal logic
        if not go:
            return sig
        try:
            sig = self.strategy(market, portfolio)
        except Exception:
            self.strategy_errors += 1
            logger.exception("strategy raised: this tick sends nothing")
            return None
        if self.risk.killed:
            return None                                      # the risk layer's switch is on
        return self.guard.allow(self._spread_gate(sig, market, portfolio), market, portfolio)


if __name__ == "__main__":
    try:
        _finale_run(ShippedTrader(persist_trip=True))
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")
