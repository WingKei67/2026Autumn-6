"""team/finale_wk.py — the finale's decision logic (Phase 5 Part A), pure Python and unit-tested offline.

(Renamed 2026-12-11 from team/finale.py, the name it had in the Dec 6 finale; owner Yao Zhao. See team/trader_finale_wk.py.)

Three things the finale scores, besides staying up inside the limits:

1. The house desk's tells. Every finale venue runs a house execution desk (buyer_id / seller_id =
   "house_desk"). A small marketable order of its own (a tell) announces a large desk order 3 ticks later,
   in the tell's direction or the opposite one, or nothing. Learned from the course's week-9 history
   (research/phase5/desk_tells.py, sessions 0-139 train, 140-199 test): the tell's SIZE carries the rule -
   sizes 3 and 6 announce the same direction, 4 and 5 the opposite, 1, 2, 7 and 8 nothing usable
   (84.5 % right on the 8,191 scored test moments, 95 % CI 83.7-85.3 %; follow / fade / momentum ~50 %).
   A desk order that walks two price levels prints twice in one tick, so prints are grouped per
   (venue, symbol, side) for GROUP_S seconds and the group's TOTAL size is the tell's size.
2. The NEWS tape. A headline arrives as session_event NEWS with data {symbol, headline, source, tick, id}.
   NewsModel (research/phase5/news_sentiment.py, trained on the course's 1,000 practice headlines) returns
   +1 / -1 / 0 (abstain). Tier 1: a headline template seen in practice -> its label. Tier 2: lexicon and a
   logistic model must agree. Duplicates (same id, or same symbol and text) are dropped.
3. ARENA-10 futures: a deliberate FLAT policy. `is_future` is what the risk gate uses to refuse any order
   that would open or grow a futures position (team/trader_finale_wk.py, FinaleRiskManager).

Nothing here touches the network; the trader turns `Action`s into risk-checked orders.
"""
from __future__ import annotations

import json
import math
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path

MODEL_DIR = Path(__file__).resolve().parent / "models"
DESK_ID = "house_desk"
FUTURES_PREFIXES = ("ARENA",)          # ARENA-10 is "ARENA10"; any future the venue lists by asset_type also counts


def is_future(symbol: str, asset_types: dict[str, str] | None = None) -> bool:
    if asset_types and asset_types.get(symbol, "equity") != "equity":
        return True
    return symbol.upper().startswith(FUTURES_PREFIXES)


# ── the desk's tells ────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Tell:
    venue: str
    symbol: str
    side: int          # +1 the desk bought, -1 it sold
    qty: int           # total size of the order group
    n_prints: int
    t: float           # monotonic time of the first print


class DeskTellModel:
    """Size -> direction multiplier (+1 same as the tell, -1 opposite, 0 abstain), from the research artifact."""

    def __init__(self, rule: dict[int, int], max_qty: int = 8, name: str = "desk_tell_v1",
                 p_same: dict[int, float] | None = None) -> None:
        self.rule = {int(k): int(v) for k, v in rule.items()}
        self.max_qty = int(max_qty)
        self.name = name
        self.p_same = {int(k): float(v) for k, v in (p_same or {}).items()}

    @classmethod
    def load(cls, path: Path | str = MODEL_DIR / "desk_tell_v1.json") -> "DeskTellModel":
        d = json.loads(Path(path).read_text())
        return cls(d["rule"], d.get("tell_max_qty", 8), d.get("name", "desk_tell_v1"), d.get("p_same"))

    def predict(self, qty: int, side: int) -> int:
        """+1 buy / -1 sell / 0 no view, for a tell of total size `qty` on side `side`."""
        if side not in (1, -1) or not (1 <= qty <= self.max_qty):
            return 0
        return self.rule.get(int(qty), 0) * side

    def confidence(self, qty: int) -> float:
        p = self.p_same.get(int(qty))
        return 0.5 if p is None else max(p, 1 - p)


class DeskTellTracker:
    """Groups desk prints into orders and emits the small ones (tells) once their group has closed."""

    def __init__(self, group_s: float = 0.15, max_qty: int = 8) -> None:
        self.group_s = group_s
        self.max_qty = max_qty
        self._open: dict[tuple[str, str, int], list] = {}     # key -> [t0, qty, n]
        self._closed: list[Tell] = []                          # closed by a later print, not yet flushed
        self.n_prints = 0
        self.n_groups = 0
        self.n_tells = 0

    def on_print(self, venue: str, symbol: str, buyer_id: str, seller_id: str, qty: int,
                 now: float | None = None) -> bool:
        """Feed every public print; returns True when it was a desk print."""
        if buyer_id == seller_id or DESK_ID not in (buyer_id, seller_id) or qty <= 0:
            return False
        now = time.monotonic() if now is None else now
        side = 1 if buyer_id == DESK_ID else -1
        g = self._open.get((venue, symbol, side))
        if g is None or now - g[0] > self.group_s:
            if g is not None:                       # a stale group that was never flushed: close it first
                t = self._close((venue, symbol, side), g)
                if t is not None:
                    self._closed.append(t)
            self._open[(venue, symbol, side)] = [now, int(qty), 1]
        else:
            g[1] += int(qty)
            g[2] += 1
        self.n_prints += 1
        return True

    def _close(self, key, g) -> Tell | None:
        self.n_groups += 1
        if g[1] <= self.max_qty:
            self.n_tells += 1
            return Tell(key[0], key[1], key[2], g[1], g[2], g[0])
        return None

    def flush(self, now: float | None = None) -> list[Tell]:
        now = time.monotonic() if now is None else now
        out, self._closed = self._closed, []
        for key in [k for k, g in self._open.items() if now - g[0] > self.group_s]:
            t = self._close(key, self._open.pop(key))
            if t is not None:
                out.append(t)
        return out


# ── the news tape ───────────────────────────────────────────────────────────
_TOKEN = re.compile(r"[a-z<>']+")


class NewsModel:
    """Headline -> (direction, confidence, tier). direction: +1 buy, -1 sell, 0 abstain."""

    def __init__(self, d: dict) -> None:
        self.name = d.get("name", "news_v1")
        self.classes = [int(c) for c in d["classes"]]
        self.intercept = {int(k): float(v) for k, v in d["intercept"].items()}
        self.coef = {int(k): v for k, v in d["coef"].items()}
        self.templates = {k: int(v) for k, v in d.get("templates", {}).items()}
        self.company = d.get("company", {})
        self.pos = set(d.get("lexicon_pos", []))
        self.neg = set(d.get("lexicon_neg", []))
        self.p_dir = float(d.get("p_dir", 0.85))
        self.p_agree = float(d.get("p_agree", 0.40))
        names = [n for ns in self.company.values() for n in ns] + [s.lower() for s in self.company]
        self._names = sorted(set(names), key=len, reverse=True)
        self._name_re = re.compile(r"\b(" + "|".join(re.escape(n) for n in self._names) + r")\b(?:'s)?") \
            if self._names else None

    @classmethod
    def load(cls, path: Path | str = MODEL_DIR / "news_v1.json") -> "NewsModel":
        return cls(json.loads(Path(path).read_text()))

    def normalize(self, text: str) -> str:
        t = text.lower()
        if self._name_re is not None:
            t = self._name_re.sub(" <co> ", t)
        t = re.sub(r"\d+(\.\d+)?%?", " <num> ", t)
        return re.sub(r"\s+", " ", re.sub(r"[^a-z<>' ]", " ", t)).strip()

    def lexicon(self, text: str) -> int:
        w = re.findall(r"[a-z']+", text.lower())
        p, n = sum(x in self.pos for x in w), sum(x in self.neg for x in w)
        return 0 if p == n else (1 if p > n else -1)

    def proba(self, norm: str) -> dict[int, float]:
        toks = _TOKEN.findall(norm)
        feats = set(toks) | {f"{a} {b}" for a, b in zip(toks, toks[1:])}
        z = {c: self.intercept[c] + sum(self.coef[c].get(f, 0.0) for f in feats) for c in self.classes}
        m = max(z.values())
        e = {c: math.exp(v - m) for c, v in z.items()}
        s = sum(e.values())
        return {c: v / s for c, v in e.items()}

    def direction(self, headline: str) -> tuple[int, float, str]:
        if not headline or not headline.strip():
            return 0, 0.0, "empty"
        norm = self.normalize(headline)
        if norm in self.templates:
            return self.templates[norm], 1.0, "template"
        p = self.proba(norm)
        lex = self.lexicon(headline)
        if lex != 0:
            return (lex, p.get(lex, 0.0), "lexicon+model") if p.get(lex, 0.0) >= self.p_agree \
                else (0, p.get(lex, 0.0), "disagree")
        c = max(p, key=p.get)
        if c != 0 and p[c] >= self.p_dir:
            return c, p[c], "model"
        return 0, p[c], "abstain"


class NewsDeduper:
    """Drops a headline already seen (same id, or the same symbol and normalized text within `window_s`)."""

    def __init__(self, window_s: float = 600.0, cap: int = 5000) -> None:
        self.window_s = window_s
        self._ids: OrderedDict[str, float] = OrderedDict()
        self._texts: OrderedDict[tuple[str, str], float] = OrderedDict()
        self.cap = cap

    def seen(self, venue: str, nid: str | None, symbol: str, norm: str, now: float) -> bool:
        for od in (self._ids, self._texts):
            while od and (len(od) > self.cap or now - next(iter(od.values())) > self.window_s):
                od.popitem(last=False)
        key_id = f"{venue}:{nid}" if nid else None
        key_tx = (venue, f"{symbol}|{norm}")
        if (key_id and key_id in self._ids) or key_tx in self._texts:
            return True
        if key_id:
            self._ids[key_id] = now
        self._texts[key_tx] = now
        return False


# ── the decisions the trader executes ───────────────────────────────────────
@dataclass
class Action:
    kind: str            # "desk" | "news" | "exit"
    venue: str
    symbol: str
    side: str            # "buy" | "sell"
    qty: int
    mode: str            # "touch" (IOC at our own side of our last snapshot: normally no fill, CAN fill if stale)
    #                      "take"  (IOC at the far touch: a real trade)
    why: str
    created: float
    deadline: float      # not sent after this (monotonic): a late order is a wrong-window order
    meta: dict = field(default_factory=dict)


@dataclass
class FinaleConfig:
    desk_on: bool = True
    desk_qty: int = 1
    desk_deadline_s: float = 1.5        # the large order starts 3 ticks (~3 s) after the tell
    desk_mode: str = "take"             # "take" = cross on venues whose taker fee <= desk_take_max_bp, else touch
    desk_take_max_bp: float = 15.0      # a real 1-share trade on the cheap venues; a touch IOC elsewhere
    news_on: bool = True
    news_qty: int = 5
    news_deadline_s: float = 10.0       # the move comes within about a minute
    news_take_max_bp: float = 25.0      # cross the spread only where the taker fee is this cheap
    news_hold_s: float = 75.0           # then close what the news trade opened
    news_max_per_min: int = 12
    news_quiet_s: float = 60.0          # after ANY headline on a symbol: no desk orders on it (the news window)
    group_s: float = 0.15

    @classmethod
    def from_env(cls, env) -> "FinaleConfig":
        c = cls()
        for f in c.__dataclass_fields__:
            raw = env.get("FINALE_" + f.upper())
            if raw is None:
                continue
            cur = getattr(c, f)
            setattr(c, f, raw.lower() in ("1", "true", "yes") if isinstance(cur, bool)
                    else type(cur)(raw))
        return c


class FinaleBrain:
    """Desk prints and headlines in, `Action`s out. Counters feed the state line and the readiness report."""

    def __init__(self, cfg: FinaleConfig, desk: DeskTellModel, news: NewsModel,
                 asset_types: dict[str, str] | None = None) -> None:
        self.cfg = cfg
        self.desk = desk
        self.news = news
        self.tracker = DeskTellTracker(cfg.group_s, desk.max_qty)
        self.dedup = NewsDeduper()
        self.asset_types = asset_types if asset_types is not None else {}
        self._news_times: deque[float] = deque()
        self.quiet_until: dict[str, float] = {}     # symbol -> no desk orders until (the headline's scoring window)
        self.stats = {"desk_tells": 0, "desk_views": 0, "desk_abstain": 0, "desk_quiet": 0,
                      "news_in": 0, "news_dup": 0,
                      "news_views": 0, "news_abstain": 0, "news_throttled": 0, "news_bad": 0}

    def on_print(self, venue: str, symbol: str, buyer_id: str, seller_id: str, qty: int,
                 now: float | None = None) -> None:
        if self.cfg.desk_on and not is_future(symbol, self.asset_types):
            self.tracker.on_print(venue, symbol, buyer_id, seller_id, qty, now)

    def poll(self, now: float | None = None) -> list[Action]:
        now = time.monotonic() if now is None else now
        out = []
        for t in self.tracker.flush(now):
            self.stats["desk_tells"] += 1
            d = self.desk.predict(t.qty, t.side)
            if d == 0:
                self.stats["desk_abstain"] += 1
                continue
            if now < self.quiet_until.get(t.symbol, -1.0):
                self.stats["desk_quiet"] += 1          # a headline's window is open on this stock: stay out of it
                continue
            self.stats["desk_views"] += 1
            out.append(Action("desk", t.venue, t.symbol, "buy" if d > 0 else "sell", self.cfg.desk_qty,
                              self.cfg.desk_mode, f"desk tell {t.qty}{'B' if t.side > 0 else 'S'} -> "
                              f"{'buy' if d > 0 else 'sell'} (p {self.desk.confidence(t.qty):.2f})",
                              now, t.t + self.cfg.desk_deadline_s,
                              {"tell_qty": t.qty, "tell_side": t.side, "n_prints": t.n_prints}))
        return out

    def on_news(self, venue: str, data: dict, now: float | None = None) -> Action | None:
        now = time.monotonic() if now is None else now
        self.stats["news_in"] += 1
        if not self.cfg.news_on:
            return None
        sym = str(data.get("symbol") or "").upper()
        head = str(data.get("headline") or "")
        if not sym or not head or is_future(sym, self.asset_types):
            self.stats["news_bad"] += 1
            return None
        # Whatever the decision, the next minute on this stock belongs to the headline: a desk order there would
        # count as trading a neutral headline, or dilute the net side of a directional one.
        self.quiet_until[sym] = max(self.quiet_until.get(sym, -1.0), now + self.cfg.news_quiet_s)
        norm = self.news.normalize(head)
        if self.dedup.seen(venue, str(data.get("id") or ""), sym, norm, now):
            self.stats["news_dup"] += 1
            return None
        d, conf, tier = self.news.direction(head)
        if d == 0:
            self.stats["news_abstain"] += 1
            return None
        while self._news_times and now - self._news_times[0] > 60.0:
            self._news_times.popleft()
        if len(self._news_times) >= self.cfg.news_max_per_min:
            self.stats["news_throttled"] += 1
            return None
        self._news_times.append(now)
        self.stats["news_views"] += 1
        return Action("news", venue, sym, "buy" if d > 0 else "sell", self.cfg.news_qty, "take",
                      f"news {tier} {conf:.2f}: {head[:80]}", now, now + self.cfg.news_deadline_s,
                      {"id": data.get("id"), "tier": tier, "conf": round(conf, 3), "headline": head})
