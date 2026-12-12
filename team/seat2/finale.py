"""
team/seat2/finale.py — FinaleTrader: the Phase 5 Part A bot (finale, Thu Dec 3).

    TEAM_ID=6_rings_trader_2 STRATEGY=finale TICK_INTERVAL=0.25 python -m team.seat2.trader

Three jobs, on top of RiskTrader's hard limits, halts, flashes and reconnects:

1. The house desk's tells (research/seat2/tells_model.py learnt the rule from week09_history)
   Every print with buyer_id / seller_id = house_desk reaches on_print (team/seat2/live.py).
   Prints of ONE desk order arrive together (one tick = 1 s, the prints carry no tick),
   so prints of one symbol and side within GROUP_S are summed into one order. An order
   of ≤ 8 shares is a tell. Its SIZE is the rule (84 % on 60 unseen sessions):
       3 or 6 shares → the desk works a large order the SAME way 3 ticks later  → follow
       4 or 5 shares → the OTHER way                                           → fade
       1, 2, 7, 8    → a coin flip (an order follows, its side is unrelated)   → no trade
   Entry: one marketable IOC within TELL_ACT_S (before the large order at T+3).
   Exit:  after TELL_HOLD_S (the large order runs T+3…T+7), only on a cheap venue, and
          only when no desk tell printed in that symbol for QUIET_S — an exit inside
          another tell's graded window would count as a view on it.
   A tell right after another one in its symbol (CLEAN_S) is skipped: one order, one
   window. A new tell over an open one rolls it: same way → add; the other way → one
   order closes the old trade and opens the new one.

2. NEWS headlines (research/seat2/news_model.py: TF-IDF + logistic regression, ~15 µs)
   on_event scores the headline; a direction → an entry on the next loop; no direction
   (neutral) → nothing. Exit after NEWS_HOLD_S (the move comes within ~1 minute), only
   on a cheap venue. While a news trade is open in a symbol, tells there are ignored, so
   the graded window holds one side only.

3. ARENA-10: deliberately flat. Never traded; a position (e.g. a grant) is closed.

Fees decide the size. The venue's FEE_SCHEDULE taker fee:
    ≤ LOW_FEE  real size (TELL_SHARES / NEWS_SHARES) and a round trip
    above      1 share, no exit, and at most one tell trade per TELL_GAP_HIGH_S —
               the bar is the DIRECTION of our orders, and a 400 bp taker fee on
               every tell would cost far more than the tells could ever pay
This seat never sells short (RiskTrader): a sell signal sells shares we hold (the
starting grant, or an earlier buy). No locate, no SSR, no borrow fee, no margin.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

from arena import Signal
from team.seat2.finale_news import NewsModel
from team.seat2.trader import RiskTrader

log = logging.getLogger("team.seat2.finale")

ROOT = Path(__file__).resolve().parents[2]
RULE_PATH = Path(__file__).resolve().parent / "models" / "tells_rule.json"
DEFAULT_RULE = {"tell_max_qty": 8, "follow": [3, 6], "fade": [4, 5]}

DESK = "house_desk"
FUTURES = {"ARENA10", "ARENA-10"}
GROUP_S = 0.25            # desk prints of one order arrive within this of each other
TELL_ACT_S = 2.0          # the large order starts 3 ticks (≈ 3 s) after the tell
TELL_HOLD_S = 8.0         # … and runs T+3…T+7: exit after it, outside the graded window
NEWS_ACT_S = 15.0         # a news entry not out by then is dropped
NEWS_HOLD_S = 75.0        # the move comes within about a minute
EXIT_GIVEUP_S = 30.0      # an exit that has not filled by then is abandoned (logged)
CLEAN_S = 5.5             # skip a tell with another desk tell in its symbol this shortly before
QUIET_S = 6.0             # exits wait until no desk tell printed in the symbol for this long
LOW_FEE = float(os.environ.get("FINALE_LOW_FEE", "0.003"))          # 30 bp
TELL_SHARES = int(os.environ.get("TELL_SHARES", "2"))
NEWS_SHARES = int(os.environ.get("NEWS_SHARES", "5"))
TELL_GAP_HIGH_S = float(os.environ.get("TELL_GAP_HIGH_S", "30"))    # high fee: ≤ 1 tell trade / 30 s
TELL_GAP_LOW_S = float(os.environ.get("TELL_GAP_LOW_S", "0"))
BASE_SHARES = int(os.environ.get("BASE_SHARES", "10"))            # inventory to sell from (cheap venue)
BASE_SHARES_DEAR = int(os.environ.get("BASE_SHARES_DEAR", "4"))   # … on an expensive venue
TOPUP_RETRY_S = 5.0       # one top-up attempt per symbol per 5 s (an auction drops IOCs silently)
EQUITIES = os.environ.get("FINALE_SYMBOLS", "AAPL,MSFT,NVDA,TSLA,AMZN,GOOGL,META,NFLX,AMD").split(",")
STATS_EVERY_S = 60.0


@dataclass
class Bet:
    """One directional trade in one symbol: a tell or a headline."""

    kind: str             # "tell" | "news"
    symbol: str
    side: str             # entry side
    t: float              # when the signal arrived
    act_by: float         # entry must go out before this
    exit_at: float        # round trip: undo the entry from this time on
    want: int             # entry shares
    round_trip: bool      # False → no exit (expensive venue)
    note: str = ""
    sent_t: float = 0.0   # entry sent (0 = not yet)
    filled: int = 0       # shares the entry got us, net of exit fills
    exit_t: float = 0.0   # first exit attempt


def load_rule(path: Path = RULE_PATH) -> dict:
    try:
        return {**DEFAULT_RULE, **json.loads(Path(path).read_text())}
    except (OSError, ValueError):
        return dict(DEFAULT_RULE)


class FinaleTrader(RiskTrader):

    def __init__(self) -> None:
        super().__init__()
        self.rule = load_rule()
        self.follow = set(self.rule["follow"])
        self.fade = set(self.rule["fade"])
        self.tell_max = int(self.rule["tell_max_qty"])
        self.news = NewsModel.load()
        self.bets: dict[str, Bet] = {}
        self._desk: dict[tuple[str, int], list] = {}     # (symbol, ±1) → [t_first, qty]
        self._last_tell_t = -1e18
        self._last_small: dict[str, float] = {}           # symbol → last desk tell (any size)
        self._news_t: dict[str, float] = {}               # symbol → last headline (any tone)
        self._topup_t: dict[str, float] = {}              # symbol → last top-up attempt
        self._stats_t = 0.0
        self.stats = collections.Counter()
        self.reaction_ms: list[float] = []
        log.info("FINALE rule follow %s fade %s (tells ≤ %d) · news model %s (threshold %.2f)",
                 sorted(self.follow), sorted(self.fade), self.tell_max, self.news.kind, self.news.threshold)

    # ── fees → size ─────────────────────────────────────────────────────

    @property
    def cheap(self) -> bool:
        return self.flash_taker <= LOW_FEE

    def _size(self, kind: str) -> int:
        if not self.cheap:
            return 1
        return TELL_SHARES if kind == "tell" else NEWS_SHARES

    # ── the desk's prints → tells ───────────────────────────────────────

    def tell_side(self, qty: int, desk_side: int) -> int:
        """+1 buy / −1 sell / 0 no trade, for a desk order of qty shares on desk_side."""
        if qty > self.tell_max:
            return 0
        if qty in self.follow:
            return desk_side
        if qty in self.fade:
            return -desk_side
        return 0

    def on_print(self, msg) -> None:
        """Every print on the primary (team/seat2/live.py): collect the desk's orders."""
        if DESK not in (msg.buyer_id, msg.seller_id) or msg.buyer_id == msg.seller_id:
            return
        if msg.symbol in FUTURES:
            return
        side = 1 if msg.buyer_id == DESK else -1
        key, now = (msg.symbol, side), self.now()
        g = self._desk.get(key)
        if g and now - g[0] <= GROUP_S:
            g[1] += int(msg.quantity)
            return
        if g:
            self._desk_order(key, g)
        self._desk[key] = [now, int(msg.quantity)]

    def _flush_desk(self, now: float) -> None:
        for key, g in list(self._desk.items()):
            if now - g[0] > GROUP_S:
                del self._desk[key]
                self._desk_order(key, g)

    def _desk_order(self, key: tuple[str, int], g: list) -> None:
        """One complete desk order: a tell we trade, or nothing."""
        (sym, desk_side), (t, qty) = key, g
        if qty > self.tell_max:
            return
        self.stats[f"tell_q{qty}"] += 1
        prev, self._last_small[sym] = self._last_small.get(sym, -1e18), t
        d = self.tell_side(qty, desk_side)
        if not d:
            return
        self.stats["tell_rule"] += 1
        old = self.bets.get(sym)
        if (old and old.kind == "news") or sym in self.flashes or self.is_halted(sym):
            self.stats["tell_blocked"] += 1
            return
        if not self._news_quiet(sym, t):
            self.stats["tell_news_window"] += 1     # a headline's window: only the headline trades
            return
        # another desk tell just before this one: our order would sit in BOTH graded
        # windows, and the other may be a coin-flip size — skip the ambiguous one
        if t - prev < CLEAN_S:
            self.stats["tell_unclean"] += 1
            return
        gap = TELL_GAP_LOW_S if self.cheap else TELL_GAP_HIGH_S
        if t - self._last_tell_t < gap:
            self.stats["tell_rate_limited"] += 1
            return
        self._last_tell_t = t
        side = "buy" if d > 0 else "sell"
        want, filled = self._size("tell"), 0
        if old and old.filled > 0:               # an open tell trade in this symbol
            if old.side == side:
                filled = old.filled              # same way: add, and exit it all later
            else:
                want += old.filled               # the other way: close it in the same order
                filled = -old.filled
            self.stats["tell_rolled"] += 1
        self.bets[sym] = Bet("tell", sym, side, t, t + TELL_ACT_S, t + TELL_HOLD_S,
                             want, self.cheap, filled=filled,
                             note=f"desk {'buy' if desk_side > 0 else 'sell'} {qty}")
        log.info("TELL %s desk %s %d → %s %s", sym, "buy" if desk_side > 0 else "sell", qty,
                 "FOLLOW" if qty in self.follow else "FADE", side)

    # ── news ────────────────────────────────────────────────────────────

    def on_event(self, event: str, message: str, data: dict) -> None:
        super().on_event(event, message, data)
        if event == "NEWS":
            self.on_news(message, data or {})

    def on_news(self, message: str, data: dict) -> None:
        """Score at once (µs); the order goes out on the next loop (on_event cannot send)."""
        now = self.now()
        sym = data.get("symbol")
        text = data.get("headline") or message or ""
        t0 = time.perf_counter()
        side = self.news.direction(text)
        score = self.news.score(text)
        us = (time.perf_counter() - t0) * 1e6
        self.stats["news"] += 1
        if sym:
            self._news_t[sym] = now                  # neutral too: nothing else trades it for a while
        log.info("NEWS %s %s score %+.2f → %s (%.0f µs) %r", data.get("id", "?"), sym, score,
                 side or "no trade", us, text)
        if not sym or sym in FUTURES or side is None:
            self.stats["news_no_trade"] += 1
            return
        self.stats["news_directional"] += 1
        want, filled = self._size("news"), 0
        old = self.bets.get(sym)
        if old and old.kind == "news" and old.side != side and old.filled > 0:
            want += old.filled                   # the new entry also undoes the old one
            filled = -old.filled
        elif old and old.filled > 0 and old.side == side:
            filled = old.filled                  # carry the shares; exit them with this one
        elif old and old.filled > 0:
            want += old.filled                   # an opposite tell: close it in the same order
            filled = -old.filled
        self.bets[sym] = Bet("news", sym, side, now, now + NEWS_ACT_S, now + NEWS_HOLD_S,
                             want, self.cheap, note=data.get("id", ""), filled=filled)

    # ── the strategy: one order per loop ────────────────────────────────

    def busy(self, symbol: str) -> bool:
        return symbol in self.bets

    def _news_quiet(self, sym: str, now: float) -> bool:
        """No headline on sym within NEWS_HOLD_S: an order now is not in any headline's window."""
        return now - self._news_t.get(sym, -1e18) >= NEWS_HOLD_S

    def _desk_quiet(self, sym: str, now: float) -> bool:
        """No desk tell on sym within QUIET_S: an order now is not in any tell's window."""
        return now - self._last_small.get(sym, -1e18) >= QUIET_S

    def _price(self, market, sym: str, side: str) -> float | None:
        """The touch we cross; a one-sided book → the venue's mark (the IOC still states the side)."""
        touch = market.best_ask(sym) if side == "buy" else market.best_bid(sym)
        return touch or self._refs.get(sym) or self.mids.get(sym)

    def decide(self, market, portfolio, now: float) -> Signal | None:
        self._flush_desk(now)
        self._log_stats(now)
        return (self._flat_futures(market, portfolio)
                or self._entries(market, portfolio, now)
                or self._exits(market, portfolio, now)
                or self._topup(market, portfolio, now))

    def _flat_futures(self, market, portfolio) -> Signal | None:
        for s in FUTURES:
            pos = portfolio.positions.get(s, 0)
            if pos > 0 and (bid := market.best_bid(s)):
                log.warning("FUTURES %s position %d → closing (we stay flat)", s, pos)
                return self._order(s, "sell", pos, bid, portfolio)
            if pos < 0 and (ask := market.best_ask(s)):
                log.warning("FUTURES %s position %d → closing (we stay flat)", s, pos)
                return self._order(s, "buy", -pos, ask, portfolio)
        return None

    def _entries(self, market, portfolio, now: float) -> Signal | None:
        # headlines first (fewer, and each one counts), then tells, oldest first
        todo = sorted((b for b in self.bets.values() if not b.sent_t),
                      key=lambda b: (b.kind != "news", b.t))
        for b in todo:
            if now > b.act_by:
                log.warning("%s %s missed: no order within %.0f s", b.kind.upper(), b.symbol, b.act_by - b.t)
                self.stats[f"{b.kind}_missed"] += 1
                self._drop(b)
                continue
            touch = self._price(market, b.symbol, b.side)
            if not touch:
                continue
            if b.side == "sell" and portfolio.positions.get(b.symbol, 0) <= 0:
                log.info("%s %s sell: no shares to sell (this seat never shorts) — skipped",
                         b.kind.upper(), b.symbol)
                self.stats[f"{b.kind}_no_inventory"] += 1
                self._drop(b)
                continue
            sig = self._order(b.symbol, b.side, b.want, touch, portfolio)
            if sig:
                b.sent_t = now
                self.stats[f"{b.kind}_sent"] += 1
                ms = (now - b.t) * 1e3
                if b.kind == "news":
                    self.reaction_ms.append(ms)
                log.info("%s %s %s %d out %.0f ms after the signal (%s)", b.kind.upper(), b.symbol,
                         sig.side, sig.quantity, ms, b.note)
                return sig
        return None

    def _exits(self, market, portfolio, now: float) -> Signal | None:
        for b in list(self.bets.values()):
            if not b.sent_t or now < b.exit_at:
                continue
            if not b.round_trip or b.filled <= 0:
                if now > b.sent_t + 2.0:               # the IOC is long over
                    self._drop(b)
                continue
            if not self._desk_quiet(b.symbol, now):
                continue                               # a desk tell just printed: not in its window
            if b.kind == "tell" and not self._news_quiet(b.symbol, now):
                continue                               # a headline's window (a news trade's own exit is due at its end)
            if not b.exit_t:
                b.exit_t = now
            if now > b.exit_t + EXIT_GIVEUP_S:
                log.warning("%s %s exit abandoned with %d shares", b.kind.upper(), b.symbol, b.filled)
                self.stats["exit_abandoned"] += 1
                self._drop(b)
                continue
            side = "sell" if b.side == "buy" else "buy"
            touch = self._price(market, b.symbol, side)
            if touch and (sig := self._order(b.symbol, side, b.filled, touch, portfolio)):
                return sig
        return None

    def _topup(self, market, portfolio, now: float) -> Signal | None:
        """Keep shares to sell from (this seat never shorts), only where no window is open.

        Cheap venue: back to BASE_SHARES whenever below (the exits refill it anyway).
        Expensive venue: only when empty, to BASE_SHARES_DEAR — each share costs the fee.
        """
        base = BASE_SHARES if self.cheap else BASE_SHARES_DEAR
        low = base if self.cheap else 1
        if base <= 0:
            return None
        listed = set(market.symbols())
        for s in EQUITIES:
            if s not in listed:
                continue
            if s in self.bets or s in self.flashes or self.is_halted(s):
                continue
            if now - self._topup_t.get(s, -1e18) < TOPUP_RETRY_S:
                continue
            if not (self._desk_quiet(s, now) and self._news_quiet(s, now)):
                continue
            pos = portfolio.positions.get(s, 0)
            if pos >= low or not (ask := market.best_ask(s)):
                continue
            if sig := self._order(s, "buy", base - pos, ask, portfolio):
                self._topup_t[s] = now
                self.stats["topup"] += 1
                log.info("TOPUP %s %d → %d shares (inventory to sell from)", s, pos, pos + sig.quantity)
                return sig
        return None

    def _drop(self, b: Bet) -> None:
        if self.bets.get(b.symbol) is b:
            del self.bets[b.symbol]

    # ── fills ───────────────────────────────────────────────────────────

    def on_fill(self, side: str, symbol: str, quantity: int, price: float) -> None:
        super().on_fill(side, symbol, quantity, price)
        b = self.bets.get(symbol)
        if not b or not b.sent_t:
            return
        b.filled += quantity if side == b.side else -quantity
        if b.exit_t and b.filled <= 0:
            self._drop(b)

    def on_reconnect(self) -> None:
        super().on_reconnect()
        self._desk.clear()

    # ── reporting ───────────────────────────────────────────────────────

    def _log_stats(self, now: float) -> None:
        if now - self._stats_t < STATS_EVERY_S:
            return
        self._stats_t = now
        r = sorted(self.reaction_ms)
        med = f"{r[len(r) // 2]:.0f} ms" if r else "–"
        log.info("FINALE STATS taker %.1f bp (%s) · %s · news reaction median %s",
                 self.flash_taker * 1e4, "round trips" if self.cheap else "1 share, no exit",
                 dict(sorted(self.stats.items())), med)
