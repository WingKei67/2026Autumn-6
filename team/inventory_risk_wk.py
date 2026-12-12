# team/inventory_risk_wk.py — Trader 1's inventory provenance and stop policies. Owner Yao Zhao; ported unchanged from ee28a88 (team/inventory_risk.py), imports renamed to *_wk.
"""Provenance-aware inventory risk: lots, per-category exit policies, a persistent
protective-exit state machine, and a strategy risk budget (Trader 1).

Every long share the seat holds belongs to a *lot* with a provenance category:

    ENDOWMENT  starting-share grant (anchor = mark at the grant)
    IPO        primary allocation (anchor = offer price)
    LEGACY     held when this risk state was first created, or unexplained by our own
               records (anchor = venue ref at adoption, NOT the historical cost basis)
    RESTORED   core inventory the strategy sold on news and bought back (anchor = rebuy fill)
    STRATEGY   shares an alpha leg bought (anchor = fill price)

ENDOWMENT / IPO / LEGACY are *initial inventory risk*; RESTORED / STRATEGY are *active
strategy risk*. Each category has its own configurable exit policy:

    none                      never exit on price
    fixed(pct)                ref <= anchor * (1 - pct)
    vol(k, horizon, lo, hi)   ref <= anchor * (1 - clamp(k * sigma_tick * sqrt(horizon), lo, hi))
    time(pct, hold_s)         ref <= anchor * (1 - pct) continuously for hold_s seconds

A triggered lot enters a per-symbol exit: TRIGGERED (target quantity latched) -> EXITING
(an order out) -> COMPLETE (target sold). A recovery above the trigger never cancels it.
The whole state is saved atomically after every change and reloaded on restart; before
any order it is reconciled to the authoritative exchange snapshot.
"""
from __future__ import annotations

import json
import logging
import math
import os
import pathlib
import time
from collections import deque
from dataclasses import asdict, dataclass, field

ENDOWMENT, IPO, LEGACY, RESTORED, STRATEGY = "ENDOWMENT", "IPO", "LEGACY", "RESTORED", "STRATEGY"
CATEGORIES = (ENDOWMENT, IPO, LEGACY, RESTORED, STRATEGY)
INITIAL = (ENDOWMENT, IPO, LEGACY)
ACTIVE = (RESTORED, STRATEGY)
SCHEMA = 1

# Which lots a sell consumes first, by the purpose of the order that sold them.
CONSUME = {
    "derisk": (LEGACY, ENDOWMENT, IPO, RESTORED, STRATEGY),     # plan sells inventory ahead of news
    "plan_exit": (STRATEGY, RESTORED, LEGACY, ENDOWMENT, IPO),
    "event2": (STRATEGY, RESTORED, LEGACY, ENDOWMENT, IPO),
    "legacy_trim": (LEGACY, ENDOWMENT, IPO, RESTORED, STRATEGY),
    "liquidate": (LEGACY, ENDOWMENT, IPO, RESTORED, STRATEGY),  # inventory sold into a positive overshoot
}


@dataclass
class Policy:
    kind: str = "none"            # none | fixed | vol | time
    pct: float = 0.0              # fixed / time: loss threshold
    k: float = 3.0                # vol: multiples of horizon sigma
    horizon: int = 300            # vol: ticks
    lo: float = 0.015             # vol: distance floor
    hi: float = 0.10              # vol: distance cap
    hold_s: float = 300.0         # time: continuous seconds underwater

    def distance(self, sigma_tick: float | None) -> float | None:
        if self.kind in ("fixed", "time"):
            return self.pct
        if self.kind == "vol":
            if sigma_tick is None:
                return self.hi                              # no history yet: widest band
            return min(self.hi, max(self.lo, self.k * sigma_tick * math.sqrt(self.horizon)))
        return None


@dataclass
class RiskConfig:
    policies: dict = field(default_factory=dict)  # category -> Policy
    budget_frac: float = 0.01        # active strategy stop-risk budget, fraction of equity
    enabled: bool = True

    @classmethod
    def build(cls, spec: dict | None = None) -> "RiskConfig":
        """spec: {"STRATEGY": {"kind": "fixed", "pct": .015}, ..., "budget_frac": .01, "enabled": true}"""
        spec = dict(spec or {})
        pol = {c: Policy(**DEFAULT_POLICIES.get(c, {})) for c in CATEGORIES}
        for c in CATEGORIES:
            if c in spec:
                pol[c] = Policy(**spec[c])
        return cls(policies=pol, budget_frac=float(spec.get("budget_frac", 0.01)),
                   enabled=bool(spec.get("enabled", True)))

    @classmethod
    def from_env(cls) -> "RiskConfig":
        raw = os.environ.get("TRADER_RISK_POLICY")
        return cls.build(json.loads(raw) if raw else None)


# Frozen candidate defaults (see research/TRADER1_RISK_POLICY.md): active strategy risk keeps
# the existing 1.5% fade stop as a backstop; initial inventory is not stop-liquidated.
DEFAULT_POLICIES = {
    STRATEGY: {"kind": "fixed", "pct": 0.015},
    RESTORED: {"kind": "fixed", "pct": 0.015},
    ENDOWMENT: {"kind": "none"}, IPO: {"kind": "none"}, LEGACY: {"kind": "none"},
}
OFF = {c: {"kind": "none"} for c in CATEGORIES} | {"budget_frac": 1e9}


@dataclass
class Lot:
    cat: str
    qty: int
    anchor: float
    opened: float
    under_since: float | None = None     # time policy: first time continuously underwater


class InventoryRisk:
    def __init__(self, config: RiskConfig, path: pathlib.Path | None, clock=time.time):
        self.cfg, self.path, self.now = config, path, clock
        self.lots: dict[str, list[Lot]] = {}
        self.exits: dict[str, dict] = {}          # sym -> {state, target, sold, cats, trigger, at}
        self.exited_at: dict[str, float] = {}     # sym -> completion time (re-entry gate)
        self.uncertain: set[str] = set()          # unexplained quantity: no new exposure this session
        self.state_ok = True                      # False: persisted state unreadable -> block entries
        self.loaded = False
        self.had_state = False                    # a valid saved state was loaded
        self.adopted: set[str] = set()            # symbols already reconciled by this process
        self._ref_hist: dict[str, deque] = {}
        self.dirty = False

    # ── persistence ──────────────────────────────────────────────────────
    def load(self) -> None:
        self.loaded = True
        if self.path is None or not self.path.exists():
            return                                  # first run: holdings become LEGACY at adoption
        try:
            raw = json.loads(self.path.read_text())
            assert raw.get("schema") == SCHEMA
            self.lots = {s: [Lot(**l) for l in ls] for s, ls in raw["lots"].items()}
            self.exits = {s: dict(e) for s, e in raw["exits"].items()}
            self.exited_at = {s: float(t) for s, t in raw["exited_at"].items()}
            for s, ls in self.lots.items():
                assert all(l.cat in CATEGORIES and l.qty > 0 and l.anchor > 0 for l in ls), s
            for e in self.exits.values():
                assert e["state"] in ("TRIGGERED", "EXITING") and e["target"] >= e["sold"] >= 0
            self.had_state = True
        except Exception as exc:                    # never guess: block new exposure, keep exits
            logging.error("RISK STATE UNREADABLE %s (%s) — new exposure blocked this session; "
                          "holdings adopted as LEGACY at current marks", self.path, exc)
            self.lots, self.exits, self.exited_at, self.state_ok = {}, {}, {}, False

    def save(self) -> None:
        if self.path is None or not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(
            schema=SCHEMA, saved_at=self.now(),
            lots={s: [asdict(l) for l in ls] for s, ls in self.lots.items() if ls},
            exits=self.exits, exited_at=self.exited_at)))
        os.replace(tmp, self.path)                  # atomic: a crash never leaves half a file
        self.dirty = False

    def new_session(self) -> None:
        """A fresh (non-late-join) session open: per-session uncertainty is cleared."""
        if self.uncertain or not self.state_ok:
            logging.info("RISK STATE new session — clearing uncertainty %s", sorted(self.uncertain))
        self.uncertain.clear()
        self.state_ok = True

    # ── bookkeeping ──────────────────────────────────────────────────────
    def qty(self, sym, cats=CATEGORIES) -> int:
        return sum(l.qty for l in self.lots.get(sym, []) if l.cat in cats)

    def add(self, sym: str, qty: int, cat: str, anchor: float) -> None:
        if qty <= 0 or not anchor or anchor <= 0:
            return
        self.lots.setdefault(sym, []).append(Lot(cat, int(qty), float(anchor), self.now()))
        self.dirty = True

    def remove(self, sym: str, qty: int, order=None) -> list[tuple[str, int]]:
        """Consume qty from lots; LIFO within the given category order (default LIFO overall)."""
        lots, taken = self.lots.get(sym, []), []
        seq = sorted(range(len(lots)), key=lambda i: ((order.index(lots[i].cat) if order and lots[i].cat in order else 99), -i))
        left = int(qty)
        for i in seq:
            if left <= 0:
                break
            t = min(left, lots[i].qty)
            lots[i].qty -= t
            left -= t
            taken.append((lots[i].cat, t))
        self.lots[sym] = [l for l in lots if l.qty > 0]
        self.dirty = True
        return taken

    def on_sell_fill(self, sym: str, qty: int, purpose: str | None) -> None:
        e = self.exits.get(sym)
        if purpose == "exit" and e:
            self.remove(sym, qty, tuple(e["cats"]) + CATEGORIES)
            e["sold"] += qty
            if e["sold"] >= e["target"]:
                self._complete(sym, "target sold")
        else:
            self.remove(sym, qty, CONSUME.get(purpose or "", None))

    def _complete(self, sym: str, why: str) -> None:
        e = self.exits.pop(sym)
        self.exited_at[sym] = self.now()
        self.dirty = True
        logging.warning("RISK STOP EXIT COMPLETE %s — %s (sold %d of %d, cats %s)",
                        sym, why, e["sold"], e["target"], ",".join(e["cats"]))

    def reconcile(self, positions: dict, refs: dict, *, between_sessions: bool = False,
                  hints: dict | None = None, skip=()) -> list[str]:
        """Make lots equal the authoritative exchange quantity before any order is sized.

        Excess shares are adopted: LEGACY on a process's first sight of a symbol when no saved
        state exists (initial adoption; never the historical cost basis), ENDOWMENT
        between sessions (the only between-session change is the starting grant), the hinted
        category (IPO allocation at its offer), otherwise LEGACY + `uncertain` (no new
        exposure in that symbol this session). Exits are never suppressed by uncertainty;
        their remaining target is capped by what the exchange says we hold.
        """
        notes, hints = [], hints or {}
        for sym in sorted(set(positions) | set(self.lots)):
            if sym in skip:
                continue
            exch = max(0, int(positions.get(sym, 0)))
            mine = self.qty(sym)
            if exch != mine:
                first = not self.had_state and sym not in self.adopted
                certain = first or (exch > mine and (between_sessions or sym in hints))
                if exch > mine:
                    cat, anchor = hints.get(sym) or (
                        (ENDOWMENT if between_sessions and not first else LEGACY), refs.get(sym))
                    if not anchor:
                        continue                      # cannot anchor yet; retried next snapshot
                    self.add(sym, exch - mine, cat, anchor)
                    notes.append(f"{sym} +{exch - mine} adopted as {cat} @ {anchor:.2f}")
                else:
                    self.remove(sym, mine - exch)
                    notes.append(f"{sym} -{mine - exch} (exchange holds {exch})")
                if not certain:
                    self.uncertain.add(sym)
                    notes[-1] += " UNEXPLAINED -> no new exposure this session"
            if exch == self.qty(sym):
                self.adopted.add(sym)
            e = self.exits.get(sym)
            if e:
                cap = e["sold"] + min(self.qty(sym, tuple(e["cats"])), exch)
                if cap < e["target"]:
                    e["target"] = cap
                    self.dirty = True
                if e["target"] <= e["sold"]:
                    self._complete(sym, "authoritative position already reduced")
        if notes:
            logging.warning("RISK RECONCILE %s", "; ".join(notes))
        return notes

    # ── policy evaluation ────────────────────────────────────────────────
    def note_ref(self, sym: str, ref: float) -> None:
        h = self._ref_hist.setdefault(sym, deque(maxlen=301))
        if ref and ref > 0:
            h.append(ref)

    def sigma(self, sym: str) -> float | None:
        h = self._ref_hist.get(sym)
        if not h or len(h) < 61:
            return None
        r = [math.log(b / a) for a, b in zip(h, list(h)[1:]) if a > 0 and b > 0]
        m = sum(r) / len(r)
        return math.sqrt(sum((x - m) ** 2 for x in r) / max(1, len(r) - 1))

    def evaluate(self, refs: dict, skip=()) -> list[str]:
        """Latch exits for lots whose policy fires. Returns newly triggered symbols."""
        if not self.cfg.enabled:
            return []
        fired, now = [], self.now()
        for sym, lots in self.lots.items():
            ref = refs.get(sym)
            if sym in skip or not ref or ref <= 0:
                continue
            sig = self.sigma(sym)
            for lot in lots:
                pol = self.cfg.policies[lot.cat]
                d = pol.distance(sig)
                if d is None:
                    continue
                hit = ref <= lot.anchor * (1 - d)
                if pol.kind == "time":
                    if not hit:
                        lot.under_since = None
                        continue
                    lot.under_since = lot.under_since or now
                    hit = now - lot.under_since >= pol.hold_s
                if not hit:
                    continue
                e = self.exits.get(sym)
                if e is None:
                    e = self.exits[sym] = dict(state="TRIGGERED", target=0, sold=0, cats=[],
                                               trigger=round(lot.anchor * (1 - d), 4), at=now)
                    fired.append(sym)
                if lot.cat not in e["cats"]:
                    e["cats"].append(lot.cat)
                    e["target"] = e["sold"] + self.qty(sym, tuple(e["cats"]))
                    self.dirty = True
                    logging.warning("RISK INVENTORY STOP %s %s qty=%d anchor=%.2f ref=%.2f policy=%s(%.4f)",
                                    sym, lot.cat, self.qty(sym, (lot.cat,)), lot.anchor, ref, pol.kind, d)
        return fired

    def remaining(self, sym: str) -> int:
        e = self.exits.get(sym)
        return max(0, e["target"] - e["sold"]) if e else 0

    # ── entry gates ──────────────────────────────────────────────────────
    def entry_block(self, sym: str, purpose: str, plan_t0: float | None) -> str | None:
        """Why a buy in sym must not be sent (None = allowed)."""
        if not self.state_ok:
            return "risk state unreadable this session"
        if sym in self.uncertain:
            return "unexplained quantity this session"
        if sym in self.exits:
            return "protective exit pending"
        done = self.exited_at.get(sym)
        if done is not None:
            if purpose not in ("plan_entry", "event2"):
                return "after protective exit: only a fresh event entry may buy"
            if plan_t0 is None or plan_t0 <= done:
                return "after protective exit: plan predates the exit"
        return None

    def strategy_risk(self, refs: dict) -> float:
        """Active strategy stop risk: qty x price x stop distance, over RESTORED+STRATEGY lots."""
        total = 0.0
        for sym, lots in self.lots.items():
            for lot in lots:
                if lot.cat in ACTIVE:
                    d = self.cfg.policies[lot.cat].distance(self.sigma(sym)) or 0.015
                    total += lot.qty * (refs.get(sym) or lot.anchor) * d
        return total

    def budget_room(self, refs: dict, equity: float) -> float:
        return max(0.0, self.cfg.budget_frac * equity - self.strategy_risk(refs))

    def summary(self, refs: dict) -> dict:
        out = {}
        for sym, lots in sorted(self.lots.items()):
            for lot in lots:
                c = out.setdefault(lot.cat, [0, 0.0])
                c[0] += lot.qty
                c[1] += lot.qty * (refs.get(sym) or lot.anchor)
        return {c: (q, round(v, 2)) for c, (q, v) in out.items()}
