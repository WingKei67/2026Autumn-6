"""trader_1's finale bot, shipped (HW 9): team/trader_finale_wk.py unchanged, behind a guard at the top of on_tick.

Owner: Yao Zhao, seat 6_rings_trader_1. The strategy is the code that traded the Dec 6 finale (76628a6, renamed
to team/trader_finale_wk.py); this module adds no signal and changes no parameter. It wraps that FinaleTrader in
team/kill_switch.py's RiskGuard (the team's guard, reused unchanged):

    on_tick(market, portfolio)
      0. books unknown    before the account is synced (live: after every reconnect) -> None
      1. guard.pre_tick   FIRST, before any signal logic. Daily-loss stop on what OUR fills did since the
                          open: tripped -> one closing order per call until our fills are flat -> None for the
                          rest of the session. A tick whose equity cannot be marked sends nothing.
      2. strategy         FinaleTrader.on_tick, unchanged (the finale preset sends nothing from on_tick: its
                          orders come from the desk-tell and NEWS paths, which ask team/risk.py first).
                          If it raises, the tick returns None and the bot lives on.
      3. guard.allow      cut what the strategy asks for to the per-symbol position cap, the gross notional
                          cap and the cash; drop a zero / NaN priced signal or one on a book that is not
                          two-sided or whose mid is stale.

Two kill switches, kept apart:
  * AUTOMATIC (this guard, and team/risk.py's session hard stop): a daily-loss breach trips it, it flattens and
    it latches team/risk.py's kill switch with flatten=True (source "guard"). The desk-tell, NEWS and
    secondary-venue paths all ask that switch first, so they stop too. Nothing re-arms it automatically: not a
    price or P&L recovery, not a reconnect, not a new block, not removing a kill file. Live (persist_trip, on
    when run as a program) the trip also writes the kill file sessions/KILL_<team> with "flatten" in it, so a
    restarted process stays stopped.
  * OPERATOR (the demo's scripted drill, scripts/finale_ctl.sh): a human touches the kill file and removes it
    to re-arm. team/risk.py re-arms only a kill whose source is "human" and whose reason is the kill file, so
    the drill can never clear an automatic trip.

Why the daily loss is measured on our own fills (positions minus the opening book), not on raw equity: a finale
seat opens holding a grant, and the grant's mark-to-market is not strategy P&L (Dec 6: the seat's net worth rose
while our own fills lost $2,869). Measuring the grant would trip on a market move and then sell the grant;
team/risk.py never flattens the grant either. The position and gross caps (step 3) use the full holdings, grant
included, like team/risk.py. Offline (SimSession) there is no grant and the two measures are the same.

Run:  make trader TRADER_MODULE=team.trader_shipped_wk BOT=6_rings_trader_1
      Limits: GUARD_MAX_POS_SHARES (200), GUARD_MAX_GROSS_USD (135000), GUARD_MAX_DAILY_LOSS_USD (5000), ...
"""
from __future__ import annotations

import logging

from team.kill_switch import GuardLimits, RiskGuard
from team.risk import RiskLimits
from team.trader_finale_wk import FinaleTrader
from team.trader_finale_wk import _run as _finale_run

logger = logging.getLogger("team.trader_shipped_wk")


class OwnFills:
    """The portfolio as the daily-loss stop sees it: only the shares our fills added to or took from the opening
    book, and the cash plus a CONSTANT, the opening book's value at the open (so the view starts at the seat's
    opening net worth). Changes in this view's equity are the marked P&L of our own fills, nothing else."""

    def __init__(self, portfolio, opening: dict[str, int], opening_value: float = 0.0) -> None:
        cash = getattr(portfolio, "cash", None)
        self.cash = cash + opening_value if isinstance(cash, (int, float)) else cash
        pos = dict(getattr(portfolio, "positions", None) or {})
        self.positions = {s: int(pos.get(s, 0)) - opening.get(s, 0)
                          for s in set(pos) | set(opening) if int(pos.get(s, 0)) != opening.get(s, 0)}


class ShippedFinaleTraderWK(FinaleTrader):
    """trader_1's FinaleTrader behind a RiskGuard."""

    def __init__(self, limits: RiskLimits | None = None, guard: RiskGuard | None = None,
                 guard_limits: GuardLimits | None = None, persist_trip: bool = False, **finale) -> None:
        super().__init__(limits, **finale)
        self.guard = guard or RiskGuard(guard_limits or GuardLimits.from_env())
        if self.guard.on_trip is None:
            self.guard.on_trip = self._on_guard_trip
        self.persist_trip = persist_trip              # offline runs must never write the live kill file
        self.opening: dict[str, int] | None = None    # the book at the first synced tick (the grant)
        self.opening_value = 0.0                      # ... and its value then (a constant offset)
        self.strategy_errors = 0

    def _on_guard_trip(self, reason: str) -> None:
        self.risk.kill(f"guard: {reason}", flatten=True, source="guard")   # every other order path obeys it
        path = self.risk.kill_file
        if self.persist_trip and path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"flatten\nguard: {reason}\ndelete this file to trade again\n")
                logger.error("GUARD: kill file %s written: a restart stays stopped", path)
            except OSError:
                logger.exception("GUARD: could not write the kill file %s", path)

    def strategy(self, market, portfolio):
        """The finale's on_tick decision, unchanged."""
        return super().on_tick(market, portfolio)

    def on_tick(self, market, portfolio):
        if not self.books_ready:
            return None                                       # live: positions and cash not synced yet
        if self.opening is None:
            self.guard.observe(market)
            self.opening = {s: int(q) for s, q in (getattr(portfolio, "positions", None) or {}).items() if q}
            self.opening_value = sum(q * (self.guard.mark(s) or 0.0) for s, q in self.opening.items())
        go, sig = self.guard.pre_tick(market, OwnFills(portfolio, self.opening, self.opening_value))   # FIRST
        if not go:
            return sig                                        # a closing order, or None
        try:
            sig = self.strategy(market, portfolio)
        except Exception:
            self.strategy_errors += 1
            logger.exception("strategy raised: this tick sends nothing")
            return None
        if self.risk.killed:
            return None                                       # team/risk.py's switch is on (any reason)
        return self.guard.allow(sig, market, portfolio)


Trader = ShippedFinaleTraderWK


if __name__ == "__main__":
    try:
        _finale_run(ShippedFinaleTraderWK(persist_trip=True))
    except KeyboardInterrupt:
        print("Trader stopped. Existing positions remain in the account.")
